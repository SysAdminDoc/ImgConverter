"""Tests for v3.0.0 features: CLI parsing, presets, watermark, canvas, tone
mapping, quality targeting, only-if-smaller, DPI, ICC, recompress, BigTIFF,
multi-frame, and scan exclude patterns."""
import ast
import json
import inspect
import os
import re
import sys
import tomllib
import types
import zipfile

import pytest
from pathlib import Path
from PIL import Image

from imgconverter import (
    _apply_canvas,
    _apply_edits,
    _recompress_jpeg_lossless,
    _split_alpha,
    _strip_exif_fields,
    _ThumbnailLoader,
    _dedup_scan,
    _has_edits,
    _build_convert_options,
    _parse_hex_rgb,
    _prune_watch_state,
    _size_or_zero,
    _watch_error_is_transient,
    ADJUST_PRESETS,
    SOCIAL_PRESETS,
    _build_parser,
    _is_cli_only_argv,
    _build_quality_mode,
    _common_parent_for_paths,
    _convert_animated_or_sequence,
    _estimate_output_size,
    import_preset_bundle,
    _load_queue_state,
    _load_watch_profiles,
    _install_shell_integration,
    _parse_canvas,
    _run_cli,
    _ssimulacra2_score,
    build_cli_parity_matrix,
    CLI_FLAG_PARITY,
    _validate_cli_args,
    _save_queue_state,
    _save_watch_profiles,
    build_backend_info,
    convert_file,
    ConvertOptions,
    DecodeResourcePolicy,
    ERROR_CODE_RESOURCE_LIMIT,
    count_frames,
    has_transparency,
    list_presets,
    scan_directory,
    ConvertResult,
    EXIT_OK,
    EXIT_PARTIAL_FAILURE,
    EXIT_CANCELLED,
    PRESETS,
    QUEUE_STATE_PATH,
    HAS_JPEG_RECOMPRESS,
    HAS_JXL,
    export_support_bundle,
)


# ── 1. CLI arg parsing ───────────────────────────────────────────────────────


class TestCLIParsing:
    """Verify the argparse namespace produced by _build_parser."""

    def test_basic_flags(self):
        parser = _build_parser()
        args = parser.parse_args(["-i", "/photos", "-o", "/out", "-f", "webp", "-q", "80"])
        assert args.input == "/photos"
        assert args.output == "/out"
        assert args.format == "webp"
        assert args.quality == 80

    def test_cli_only_detection_covers_equals_and_admin_forms(self):
        assert _is_cli_only_argv(["imgconverter.py", "--input=C:\\photos"])
        assert _is_cli_only_argv(["imgconverter.py", "--trust-plugin=demo.py"])
        assert _is_cli_only_argv(["imgconverter.py", "--watch"])
        assert _is_cli_only_argv(["imgconverter.py", "--register-shell"])
        assert not _is_cli_only_argv(["imgconverter.py"])

    def test_advanced_flags(self):
        parser = _build_parser()
        args = parser.parse_args([
            "-i", "/src",
            "--progressive", "--chroma-420", "--srgb", "--lossless",
            "--strip-metadata", "--skip-existing",
        ])
        assert args.progressive is True
        assert args.chroma_420 is True
        assert args.srgb is True
        assert args.lossless is True
        assert args.strip_metadata is True
        assert args.skip_existing is True

    def test_v3_flags(self):
        parser = _build_parser()
        args = parser.parse_args([
            "-i", "/src",
            "--watermark", "Test|center|0.5",
            "--canvas", "800x600",
            "--canvas-bg", "#FF0000",
            "--tone-map", "reinhard",
            "--dpi", "300",
            "--icc", "sRGB",
            "--target-kb", "200",
            "--only-if-smaller", "25",
        ])
        assert args.watermark == "Test|center|0.5"
        assert args.canvas == "800x600"
        assert args.canvas_bg == "#FF0000"
        assert args.tone_map == "reinhard"
        assert args.dpi == 300
        assert args.icc == "sRGB"
        assert args.target_kb == 200.0
        assert args.only_if_smaller == 25.0

    def test_exclude_repeatable(self):
        parser = _build_parser()
        args = parser.parse_args([
            "-i", "/src",
            "--exclude", "*.thumb.*",
            "--exclude", "cache/**",
        ])
        assert args.exclude == ["*.thumb.*", "cache/**"]

    def test_files_flag_accepts_multiple_paths(self):
        parser = _build_parser()
        args = parser.parse_args(["--files", "a.png", "b.jpg", "-f", "webp"])
        assert args.input is None
        assert args.files == ["a.png", "b.jpg"]
        assert args.format == "webp"


class TestCLIValidation:

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["--input", "photos", "--workers", "0"], "--workers"),
            (["--input", "photos", "--workers", "33"], "--workers"),
            (["--input", "photos", "--quality", "49"], "--quality"),
            (["--input", "photos", "--quality", "101"], "--quality"),
            (["--input", "photos", "--png-level", "0"], "--png-level"),
            (["--input", "photos", "--avif-speed", "11"], "--avif-speed"),
            (["--input", "photos", "--target-kb", "0"], "--target-kb"),
            (["--input", "photos", "--target-psnr", "-1"], "--target-psnr"),
            (["--input", "photos", "--target-ssimulacra2", "0"], "--target-ssimulacra2"),
            (["--input", "photos", "--target-ssimulacra2", "-5"], "--target-ssimulacra2"),
            (["--input", "photos", "--only-if-smaller", "100"], "--only-if-smaller"),
            (["--input", "photos", "--dpi", "0"], "--dpi"),
            (["--input", "photos", "--resize", "scale:0"], "--resize value"),
            (["--input", "photos", "--resize", "bad"], "--resize"),
            (["--input", "photos", "--canvas", "0x500"], "--canvas"),
            (["--input", "photos", "--max-file-size", "huge"], "--max-file-size"),
            (["--input", "photos", "--max-file-size", "0"], "--max-file-size"),
            (["--input", "photos", "--max-file-size", "-1"], "--max-file-size"),
            (["--input", "photos", "--proof", "0"], "--proof"),
            (["--input", "photos", "--proof", "-2"], "--proof"),
        ],
    )
    def test_invalid_numeric_cli_values_report_errors(self, argv, message):
        args = _build_parser().parse_args(argv)
        errors = _validate_cli_args(args)
        assert any(message in error for error in errors)

    def test_valid_numeric_cli_values_pass(self):
        args = _build_parser().parse_args([
            "--input", "photos",
            "--workers", "4",
            "--quality", "80",
            "--png-level", "6",
            "--avif-speed", "4",
            "--target-kb", "200",
            "--only-if-smaller", "25",
            "--dpi", "300",
            "--resize", "max_dim:1920",
            "--canvas", "1920x1080",
            "--max-file-size", "500MB",
        ])
        assert _validate_cli_args(args) == []

    def test_conflicting_quality_modes_rejected(self):
        args = _build_parser().parse_args([
            "--input", "photos", "--target-kb", "200", "--target-psnr", "40",
        ])
        errors = _validate_cli_args(args)
        assert any("mutually exclusive" in e for e in errors)

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["--input", "photos", "--watch", "--dry-run"], "--dry-run"),
            (["--input", "photos", "--watch", "--report", "report.json"], "--report"),
            (["--input", "photos", "--watch", "--progress"], "--progress"),
            (["--input", "photos", "--watch", "--use-cache"], "--use-cache"),
            (["--input", "photos", "--watch", "--resume"], "--resume"),
            (["--input", "photos", "--watch", "--dedup-warn"], "--dedup-warn"),
            (["--input", "photos", "--watch", "--when-done", "close"], "--when-done"),
        ],
    )
    def test_watch_rejects_ignored_flags(self, argv, message):
        args = _build_parser().parse_args(argv)
        assert any(message in error for error in _validate_cli_args(args))

    def test_other_ambiguous_cli_combinations_rejected(self):
        cases = [
            (["--input", "photos", "--in-place", "--output", "out"], "--in-place"),
            (["--input", "photos", "--stdin-null"], "--stdin-null"),
        ]
        for argv, message in cases:
            args = _build_parser().parse_args(argv)
            assert any(message in error for error in _validate_cli_args(args))

    def test_prefix_suffix_path_separator_rejected(self):
        for flag, attr in (("--prefix", "prefix"), ("--suffix", "suffix")):
            args = _build_parser().parse_args(["--input", "photos", flag, "../escape"])
            errors = _validate_cli_args(args)
            assert any("path separator" in e for e in errors), f"{flag} with '../' not rejected"

    def test_process_workers_reject_loaded_plugins(self, monkeypatch):
        import imgconverter

        monkeypatch.setitem(imgconverter.PLUGIN_ENCODERS, "demo", object())
        args = _build_parser().parse_args(["--input", "photos", "--use-processes"])

        assert any("--use-processes" in error for error in _validate_cli_args(args))

    def test_cli_streams_reconfigure_to_utf8_with_replacement(self, monkeypatch):
        import imgconverter

        class FakeStream:
            def __init__(self):
                self.calls = []

            def reconfigure(self, **kwargs):
                self.calls.append(kwargs)

        stdout = FakeStream()
        stderr = FakeStream()
        monkeypatch.setattr(imgconverter.sys, "stdout", stdout)
        monkeypatch.setattr(imgconverter.sys, "stderr", stderr)

        imgconverter._configure_cli_streams()

        assert stdout.calls == [{"encoding": "utf-8", "errors": "replace"}]
        assert stderr.calls == [{"encoding": "utf-8", "errors": "replace"}]


class TestSupportBundle:

    def test_parser_accepts_support_bundle_without_input(self):
        args = _build_parser().parse_args(["--support-bundle", "support.zip"])

        assert args.support_bundle == "support.zip"

    def test_support_bundle_redacts_paths_and_contains_diagnostics(self, tmp_workdir, monkeypatch):
        import imgconverter

        home = Path.home()
        log_path = tmp_workdir / "imgconverter.log"
        log_path.write_text(
            f"[INFO] opened {home / 'Pictures' / 'private.heic'}\n"
            "[INFO] conversion finished\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(imgconverter, "USER_LOG_PATH", log_path)

        bundle = tmp_workdir / "support.zip"
        written = export_support_bundle(
            bundle,
            settings_snapshot={"format": "webp", "quality": 82},
            recent_log=f"GUI log path {home / 'Pictures' / 'private.heic'}",
        )

        assert written == bundle
        with zipfile.ZipFile(bundle) as zf:
            names = set(zf.namelist())
            assert {"support.json", "recent-log.txt", "gui-log.txt"} <= names
            support_text = zf.read("support.json").decode("utf-8")
            support = json.loads(support_text)
            recent_log = zf.read("recent-log.txt").decode("utf-8")
            gui_log = zf.read("gui-log.txt").decode("utf-8")

        assert support["app"]["version"] == imgconverter.APP_VERSION
        assert support["privacy"]["source_images_included"] is False
        assert support["settings"] == {"format": "webp", "quality": 82}
        assert support["schema_version"] == imgconverter.SUPPORT_BUNDLE_SCHEMA
        assert support["evidence_schema_version"] == imgconverter.PERFORMANCE_EVIDENCE_SCHEMA
        assert support["performance"]["memory"]["sampled"] is False
        assert "dependencies" in support
        assert "native_codecs" in support
        assert isinstance(support["native_codecs"], dict)
        assert "optional_tools" in support
        assert "plugin_trust" in support["schemas"]
        assert any(row["name"] == "JPEG" for row in support["formats"])
        assert str(home) not in recent_log
        assert str(home) not in gui_log
        for text in (recent_log, gui_log):
            assert "private.heic" in text and "Pictures" not in text


class TestBackendInfo:

    def test_parser_accepts_backend_info_flags(self):
        args = _build_parser().parse_args([
            "--backend-info",
            "--backend-benchmark", "sample.png",
        ])

        assert args.backend_info is True
        assert args.backend_benchmark == "sample.png"

    def test_backend_info_reports_required_capability_boundaries(self):
        report = build_backend_info()
        required_features = {"metadata", "resize", "watermark", "tone_map", "icc", "avif", "jxl"}

        assert {"pillow", "vips"} <= set(report["backends"])
        for backend in ("pillow", "vips"):
            features = report["backends"][backend]["features"]
            assert required_features <= set(features)
            assert isinstance(report["backends"][backend]["memory_behavior"], str)

        assert report["backends"]["pillow"]["features"]["metadata"]["supported"] is True
        assert report["backends"]["vips"]["features"]["metadata"]["supported"] is False

    def test_backend_info_includes_native_codec_inventory(self):
        report = build_backend_info()
        assert report["schema_version"] == 1
        assert report["memory"]["sampled"] is False
        assert "native_codecs" in report
        codecs = report["native_codecs"]
        assert isinstance(codecs, dict)
        assert "libheif" in codecs
        assert "pillow" in codecs

    def test_backend_benchmark_exposes_versioned_evidence(self, rgb_image, tmp_workdir):
        source = tmp_workdir / "benchmark.bmp"
        rgb_image.save(source)

        report = build_backend_info(source)

        assert report["benchmark"]["schema_version"] == 1
        pillow = report["benchmark"]["backends"]["pillow"]
        assert pillow["evidence"]["format"] == "jpeg"
        assert pillow["evidence"]["backend"] == "pillow"
        assert pillow["evidence"]["dimensions"]["input"] == [200, 150]
        assert pillow["evidence"]["bytes"]["output"] > 0

    def test_vips_backend_rejects_unacknowledged_or_unsupported_options(self):
        args = _build_parser().parse_args(["--input", "photos", "--backend", "vips", "--format", "jpeg"])
        errors = _validate_cli_args(args)
        assert any("--strip-metadata" in error for error in errors)

        args = _build_parser().parse_args([
            "--input", "photos",
            "--backend", "vips",
            "--format", "jpeg",
            "--strip-metadata",
            "--resize", "max_dim:1920",
            "--watermark", "Demo|center|0.5",
        ])
        errors = _validate_cli_args(args)
        assert any("--resize" in error and "--watermark" in error for error in errors)

    def test_vips_backend_path_is_used_when_selected(self, rgb_image, tmp_workdir, monkeypatch):
        import imgconverter

        src = tmp_workdir / "source.png"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        calls = []

        def fake_vips_convert(src_path, dst_path, fmt, quality, background):
            calls.append((src_path, dst_path, fmt, quality))
            Image.open(src_path).convert("RGB").save(dst_path, "JPEG", quality=quality)
            return True, "fake-vips"

        monkeypatch.setattr(imgconverter, "HAS_VIPS", True)
        monkeypatch.setattr(imgconverter, "_vips_format_available", lambda fmt: fmt == "jpeg")
        monkeypatch.setattr(imgconverter, "_vips_convert", fake_vips_convert)

        result = imgconverter.convert_file(
            src,
            out,
            fmt="jpeg",
            jpeg_quality=77,
            preserve_metadata=False,
            backend="vips",
        )

        assert result.success is True
        assert result.dst == out / "source.jpg"
        assert calls and calls[0][2:] == ("jpeg", 77)
        assert any("backend: vips" in warning for warning in result.warnings)


class TestReleaseMetadataConsistency:

    def test_app_version_matches_pyproject(self):
        import imgconverter
        data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        assert data["project"]["version"] == imgconverter.APP_VERSION

    def test_readme_badge_matches_app_version(self):
        import imgconverter
        readme = Path("README.md").read_text(encoding="utf-8")
        assert f"Version-{imgconverter.APP_VERSION}-" in readme

    def test_readme_opening_names_every_format_and_the_download_page(self):
        import imgconverter
        opening = Path("README.md").read_text(encoding="utf-8").split("\n## ")[0]
        outputs = {"webp": "WebP", "jxl": "JPEG XL"}
        names = [*imgconverter.FORMAT_FAMILIES] + [
            outputs.get(code, code.upper()) for code in imgconverter.FORMAT_CHOICES if code != "auto"]
        assert [name for name in names if name not in opening] == []
        assert "https://github.com/SysAdminDoc/ImgConverter/releases" in opening

    def test_dependency_floors_match_across_sources(self):
        pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        reqs_text = Path("requirements.txt").read_text(encoding="utf-8")

        pyproject_deps = {
            d.split(">=")[0].strip().lower(): d.split(">=")[1].strip().split(",")[0].strip('"')
            for d in pyproject["project"]["dependencies"]
            if ">=" in d
        }
        reqs_deps = {}
        for line in reqs_text.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and ">=" in line:
                name, ver = line.split(">=", 1)
                reqs_deps[name.strip().lower()] = ver.strip()

        for pkg in ("pillow", "pillow-heif", "pyqt6"):
            assert pkg in pyproject_deps, f"{pkg} missing from pyproject.toml"
            assert pkg in reqs_deps, f"{pkg} missing from requirements.txt"
            assert pyproject_deps[pkg] == reqs_deps[pkg], (
                f"{pkg} floor mismatch: pyproject={pyproject_deps[pkg]} vs requirements={reqs_deps[pkg]}"
            )

    def test_conda_version_matches_app(self):
        import imgconverter
        conda_text = Path("packaging/conda-forge/meta.yaml").read_text(encoding="utf-8")
        assert f'version = "{imgconverter.APP_VERSION}"' in conda_text

    def test_conda_does_not_require_numpy_at_runtime(self):
        conda_text = Path("packaging/conda-forge/meta.yaml").read_text(encoding="utf-8")
        in_run = False
        in_run_constrained = False
        for line in conda_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("run:") and "constrained" not in stripped:
                in_run = True
                in_run_constrained = False
                continue
            if stripped.startswith("run_constrained:"):
                in_run = False
                in_run_constrained = True
                continue
            if stripped and not stripped.startswith("-") and not stripped.startswith("#"):
                in_run = False
                in_run_constrained = False
            if in_run and "numpy" in stripped:
                raise AssertionError(
                    f"numpy must be in run_constrained, not run: {stripped}"
                )


class TestCLIGUIPParity:

    def test_every_parser_flag_has_parity_mapping(self):
        matrix = build_cli_parity_matrix()
        missing = [row["flag"] for row in matrix if row["surface"] == "unmapped"]
        valid_surfaces = {"gui", "cli-only", "admin-only", "internal-only"}
        invalid = [
            (row["flag"], row["surface"])
            for row in matrix
            if row["surface"] not in valid_surfaces
        ]
        parser_flags = {row["flag"] for row in matrix}
        stale = sorted(set(CLI_FLAG_PARITY) - parser_flags)

        assert missing == []
        assert invalid == []
        assert stale == []

    def test_readme_documents_required_cli_flags(self):
        readme = Path("README.md").read_text(encoding="utf-8")
        matrix = build_cli_parity_matrix(readme)
        missing = [
            row["flag"]
            for row in matrix
            if row["readme_required"] and not row["in_readme"]
        ]

        assert missing == []

    def test_gui_mapped_flags_point_at_existing_mainwindow_controls(self):
        import imgconverter

        source = (
            inspect.getsource(imgconverter.MainWindow._build_ui)
            + inspect.getsource(imgconverter.MainWindow._apply_accessibility_labels)
        )
        missing = []
        for row in build_cli_parity_matrix():
            if row["surface"] != "gui":
                continue
            if not row["gui"]:
                missing.append((row["flag"], "<no widgets>"))
                continue
            for widget in row["gui"]:
                if widget not in source:
                    missing.append((row["flag"], widget))

        assert missing == []


class TestConvertOptionsParity:

    def test_convert_file_kwargs_build_convert_options(self):
        """Legacy kwargs are auto-wrapped into ConvertOptions via **kwargs."""
        opts = ConvertOptions(fmt="webp", jpeg_quality=77, progressive_jpeg=True)
        for field_name in ConvertOptions.__dataclass_fields__:
            assert hasattr(opts, field_name), f"ConvertOptions missing field: {field_name}"

    def test_convert_file_accepts_opts_kwarg(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out_dir = tmp_workdir / "out"
        opts = ConvertOptions(fmt="png")
        result = convert_file(src, out_dir, opts=opts)
        assert result.success
        assert result.dst.suffix == ".png"

    def test_preserve_structure_falls_back_when_base_is_not_ancestor(self, rgb_image, tmp_workdir):
        source_dir = tmp_workdir / "source"
        unrelated_base = tmp_workdir / "other-root"
        source_dir.mkdir()
        unrelated_base.mkdir()
        src = source_dir / "photo.bmp"
        rgb_image.save(src)
        out_dir = tmp_workdir / "out"

        result = convert_file(
            src,
            out_dir,
            fmt="png",
            preserve_structure=True,
            base_dir=unrelated_base,
        )

        assert result.success
        assert result.dst == out_dir / "photo.png"


class TestDecodeResourcePolicy:

    def test_cli_exposes_safe_defaults_and_custom_budget(self):
        parser = _build_parser()
        defaults = parser.parse_args(["--input", "photos"])
        assert defaults.max_pixels == 64_000_000
        assert defaults.max_decoded_bytes == "512MB"
        assert defaults.max_frames == 256
        assert defaults.max_decode_seconds == 0

        args = parser.parse_args([
            "--input", "photos",
            "--max-pixels", "1234",
            "--max-decoded-bytes", "2GB",
            "--max-frames", "12",
            "--max-decode-seconds", "4.5",
        ])
        assert _validate_cli_args(args) == []
        opts = _build_convert_options(args)
        assert opts.max_pixels == 1234
        assert opts.max_decoded_bytes == 2 * 1024**3
        assert opts.max_frames == 12
        assert opts.max_decode_seconds == 4.5

    def test_cli_rejects_invalid_budget_values(self):
        args = _build_parser().parse_args([
            "--input", "photos",
            "--max-pixels", "0",
            "--max-decoded-bytes", "0",
            "--max-frames", "0",
            "--max-decode-seconds", "-1",
        ])
        errors = _validate_cli_args(args)
        assert "--max-pixels must be greater than 0" in errors
        assert "--max-decoded-bytes must be a positive size like 512MB or 2GB" in errors
        assert "--max-frames must be greater than 0" in errors
        assert "--max-decode-seconds must be 0 or greater" in errors

    def test_convert_rejects_oversized_decoded_pixels(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "source.bmp"
        rgb_image.save(src)
        result = convert_file(
            src, tmp_workdir / "out",
            opts=ConvertOptions(fmt="png", max_pixels=1),
        )
        assert not result.success
        assert result.error_code == ERROR_CODE_RESOURCE_LIMIT
        assert "max-pixels" in result.error

    def test_convert_rejects_oversized_decoded_bytes(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "source.bmp"
        rgb_image.save(src)
        result = convert_file(
            src, tmp_workdir / "out",
            opts=ConvertOptions(fmt="png", max_decoded_bytes=1),
        )
        assert not result.success
        assert result.error_code == ERROR_CODE_RESOURCE_LIMIT
        assert "max-decoded-bytes" in result.error

    def test_convert_rejects_multiframe_input(self, tmp_workdir):
        first = Image.new("RGB", (8, 8), "red")
        second = Image.new("RGB", (8, 8), "blue")
        src = tmp_workdir / "animated.gif"
        first.save(src, save_all=True, append_images=[second], duration=20, loop=0)

        result = convert_file(
            src, tmp_workdir / "out",
            opts=ConvertOptions(fmt="png", max_frames=1),
        )
        assert not result.success
        assert result.error_code == ERROR_CODE_RESOURCE_LIMIT
        assert "max-frames" in result.error

    def test_decode_time_budget_is_enforced(self, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.time, "perf_counter", lambda: 2.0)
        image = Image.new("RGB", (2, 2), "red")
        try:
            with pytest.raises(imgconverter.DecodeResourceLimitError, match="max-decode-seconds"):
                imgconverter._enforce_decode_resource_policy(
                    image,
                    DecodeResourcePolicy(max_decode_seconds=1.0),
                    started_at=0.0,
                )
        finally:
            image.close()


def _relative_luminance(hex_color: str) -> float:
    raw = hex_color.lstrip("#")
    channels = [int(raw[i:i + 2], 16) / 255 for i in (0, 2, 4)]

    def linearize(channel: float) -> float:
        if channel <= 0.03928:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    r, g, b = [linearize(channel) for channel in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast_ratio(foreground: str, background: str) -> float:
    fg = _relative_luminance(foreground)
    bg = _relative_luminance(background)
    light, dark = max(fg, bg), min(fg, bg)
    return (light + 0.05) / (dark + 0.05)


def _style_block(stylesheet: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{(?P<body>.*?)\}}", stylesheet, re.S)
    return "" if match is None else match.group("body")


def test_checkboxes_have_a_visible_outline_and_check_mark(qtbot, tmp_path, monkeypatch):
    import imgconverter
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QCheckBox, QVBoxLayout, QWidget

    monkeypatch.setattr(imgconverter, "USER_CACHE_DIR", tmp_path)
    panel = QWidget()
    qtbot.addWidget(panel)
    panel.setStyleSheet(imgconverter._style_with_check_mark())
    layout = QVBoxLayout(panel)
    boxes = {state: QCheckBox("Convert in place") for state in ("off", "on", "disabled")}
    for box in boxes.values():
        layout.addWidget(box)
    boxes["on"].setChecked(True)
    boxes["disabled"].setEnabled(False)
    panel.resize(240, 120)
    shot = panel.grab().toImage()
    page = imgconverter.CAT["base"]

    def indicator(box):
        top = box.geometry().top()
        return [QColor(shot.pixel(x, y)).name() for x in range(box.geometry().left(), box.geometry().left() + 22)
                for y in range(top, top + box.height())]

    for state, box in boxes.items():
        assert max(_contrast_ratio(color, page) for color in indicator(box)) >= 3, state
    blue, mark = imgconverter.CAT["blue"], imgconverter.CAT["crust"]
    checked = indicator(boxes["on"])
    assert checked.count(blue) > 20
    assert sum(_contrast_ratio(color, blue) > 3 and color != page for color in checked) > 5


class TestStylesheetAccessibility:

    def test_readable_stylesheet_pairs_meet_wcag_aa(self):
        import imgconverter

        failures = []
        for selector, foreground, background in imgconverter.STYLESHEET_READABLE_PAIRS:
            ratio = _contrast_ratio(imgconverter.CAT[foreground], imgconverter.CAT[background])
            if ratio < imgconverter.WCAG_AA_NORMAL_TEXT_CONTRAST:
                failures.append((selector, foreground, background, round(ratio, 2)))

        assert failures == []

    def test_focus_styles_exist_for_interactive_controls(self):
        import imgconverter

        missing = []
        weak = []
        for selector in imgconverter.STYLESHEET_FOCUS_SELECTORS:
            body = _style_block(imgconverter.STYLESHEET, selector)
            if not body:
                missing.append(selector)
            elif not any(prop in body for prop in ("border", "background", "color")):
                weak.append(selector)

        assert missing == []
        assert weak == []

    def test_stylesheet_uses_bounded_corner_radius_scale(self):
        import imgconverter

        radii = {
            int(value)
            for value in re.findall(r"border-radius:\s*(\d+)px", imgconverter.STYLESHEET)
        }

        assert radii <= set(imgconverter.ALLOWED_RADIUS_PX)
        assert 999 not in radii

    def test_main_window_controls_have_accessible_names(self, monkeypatch):
        import imgconverter

        if not imgconverter.HAS_PYQT6:
            pytest.skip("PyQt6 not available")

        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        monkeypatch.setattr(imgconverter.MainWindow, "_apply_dark_titlebar", lambda self: None)
        monkeypatch.setattr(imgconverter.MainWindow, "_restore_state", lambda self: None)
        monkeypatch.setattr(imgconverter.MainWindow, "_log_startup", lambda self: None)
        monkeypatch.setattr(imgconverter, "_diag_log", lambda *_args, **_kwargs: None)

        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        window = imgconverter.MainWindow()
        try:
            missing = []
            wrong = []
            for attr, name, desc in imgconverter.MAIN_WINDOW_ACCESSIBILITY_LABELS:
                widget = getattr(window, attr, None)
                if widget is None:
                    missing.append(attr)
                elif widget.accessibleName() != name or widget.accessibleDescription() != desc:
                    wrong.append((attr, widget.accessibleName(), widget.accessibleDescription()))

            assert missing == []
            assert wrong == []
        finally:
            window.close()
            window.deleteLater()
            app.processEvents()


class TestI18nFormatting:
    def test_qt_translation_calls_use_literal_source_text(self):
        source = Path("imgconverter.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        violations = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "tr"
                and node.args
                and isinstance(node.args[0], ast.JoinedStr)
            ):
                violations.append(node.lineno)

        assert violations == []


class TestDependencyFloors:
    """Verify documented dependency floors stay synced across install paths."""

    def test_required_floors_synced(self):
        import imgconverter

        root = Path(__file__).resolve().parents[1]
        requirements = (root / "requirements.txt").read_text(encoding="utf-8")
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        conda = (root / "packaging" / "conda-forge" / "meta.yaml").read_text(encoding="utf-8")
        assert imgconverter.DEP_FLOORS["PIL"][1] == "13.0.0"
        assert imgconverter.DEP_FLOORS["pillow_heif"][1] == "1.9.0"
        for module in imgconverter.REQUIRED_DEPS:
            package, floor = imgconverter.DEP_FLOORS[module]
            assert f"\n{package}>={floor}\n" in requirements
            assert f"{package}>={floor}" in project["dependencies"]
            assert f"- {package.lower()} >={floor}\n" in conda
        assert conda.count(f"- python {project['requires-python']}\n") == 2

    def test_extras_mark_packages_that_need_a_newer_python(self):
        import imgconverter

        root = Path(__file__).resolve().parents[1]
        extras = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
        singles = [requirement for name, listed in extras.items() if name not in ("all", "dev")
                   for requirement in listed]
        assert sorted(extras["all"]) == sorted(singles)
        for module, (major, minor) in imgconverter.DEP_MIN_PYTHON.items():
            package = imgconverter.DEP_FLOORS[module][0]
            listed = [requirement for requirement in singles if requirement.startswith(f"{package}>=")]
            assert listed == [f"{package}>={imgconverter.DEP_FLOORS[module][1]}; python_version >= '{major}.{minor}'"]


class TestPyInstallerGuards:

    def test_freeze_support_runs_before_heavy_imports(self):
        source = Path("imgconverter.py").read_text(encoding="utf-8")

        freeze_idx = source.index("multiprocessing.freeze_support()")
        deps_idx = source.index("_check_required_deps_or_exit()")
        pillow_idx = source.index("from PIL import Image")

        assert freeze_idx < deps_idx < pillow_idx

    def test_runtime_hook_guards_frozen_workers(self):
        root = Path(__file__).resolve().parents[1]
        hook = root / "packaging" / "runtime_hook_mp.py"
        assert hook.exists()
        assert "multiprocessing.freeze_support()" in hook.read_text(encoding="utf-8")

        spec = (root / "ImgConverter.spec").read_text(encoding="utf-8")
        assert "runtime_hooks=['packaging/runtime_hook_mp.py']" in spec

    def test_third_party_notices_list_every_bundled_component(self, tmp_path):
        import runpy
        from importlib import metadata
        import imgconverter

        root = Path(__file__).resolve().parents[1]
        tool = runpy.run_path(str(root / "tools" / "third_party_notices.py"))
        text = tool["main"](tmp_path / "NOTICES.txt").read_text(encoding="utf-8")
        for name in tool["BUNDLED"]:
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            _, found, rest = text.partition(f"\n{dist.metadata['Name']} {dist.version}\n")
            assert found, name
            license_line, source_line = rest.split("\n")[:2]
            assert license_line.startswith("License: ") and source_line.startswith("Source: http"), name
        assert "GNU GENERAL PUBLIC LICENSE" in text
        assert imgconverter._third_party_notices_path() == root / "THIRD_PARTY_NOTICES.txt"

    def test_install_deps_refuses_frozen_executable(self, monkeypatch, capsys):
        import imgconverter

        def fail_check_call(*_args, **_kwargs):
            raise AssertionError("pip subprocess should not run from a frozen executable")

        monkeypatch.setattr(imgconverter.sys, "frozen", True, raising=False)
        monkeypatch.setattr(imgconverter.subprocess, "check_call", fail_check_call)

        code = imgconverter._install_deps(include_optional=True)

        assert code == imgconverter.EXIT_INPUT_ERROR
        assert "packaged executable" in capsys.readouterr().err

    def test_install_deps_skips_what_this_python_cant_install(self, monkeypatch, capsys):
        import imgconverter

        asked = []
        monkeypatch.setattr(imgconverter.subprocess, "check_call", lambda command, **_kw: asked.append(command[5]))

        assert imgconverter._install_deps(include_optional=True, python=(3, 11)) == 0
        assert not [spec for spec in asked if spec.startswith("imagecodecs")]
        assert "imagecodecs>=2026.11.11 skipped: it needs Python 3.12 or newer, and this is 3.11" in capsys.readouterr().out
        asked.clear()
        assert imgconverter._install_deps(include_optional=True, python=(3, 12)) == 0
        assert "imagecodecs>=2026.11.11" in asked


class TestBrandingAssets:

    def test_icon_master_is_transparent_and_windows_icon_is_multiresolution(self):
        root = Path(__file__).resolve().parents[1]
        with Image.open(root / "icon.png") as master:
            assert master.size == (1024, 1024)
            assert master.mode == "RGBA"
            alpha = master.getchannel("A")
            assert alpha.getpixel((0, 0)) == 0
            assert alpha.getpixel((1023, 1023)) == 0
            left, top, right, bottom = alpha.getbbox()
            margins = (left, top, master.width - right, master.height - bottom)
            assert all(80 <= margin <= 150 for margin in margins)
            opaque_colors = {
                pixel[:3] for pixel in master.get_flattened_data() if pixel[3] == 255
            }
            assert (108, 124, 255) in opaque_colors
            assert (8, 16, 30) in opaque_colors

        with Image.open(root / "icon.ico") as windows_icon:
            sizes = windows_icon.ico.sizes()
            assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= sizes

    def test_runtime_icon_loads_packaged_brand_asset(self, qapp):
        import imgconverter

        icon = imgconverter._create_app_icon()

        assert not icon.isNull()
        assert not icon.pixmap(32, 32).isNull()

    def test_runtime_icon_has_matching_vector_fallback(self, qapp, monkeypatch, tmp_path):
        import imgconverter

        monkeypatch.setattr(imgconverter, "_branding_icon_path", lambda: tmp_path / "missing.png")

        icon = imgconverter._create_app_icon(64)

        assert not icon.isNull()
        assert not icon.pixmap(16, 16).isNull()


class TestSelectedFileCLI:
    """Verify shell-integration style selected files are valid CLI inputs."""

    def test_input_can_be_single_file(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "single.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"

        args = _build_parser().parse_args([
            "--input", str(src), "--output", str(out), "--format", "png",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_OK
        assert (out / "single.png").exists()

    def test_bare_paths_open_the_window_but_never_ride_along_a_cli_run(self, tmp_workdir, monkeypatch):
        import imgconverter
        photo = tmp_workdir / "photo.jpg"
        assert _build_parser().parse_args([str(photo)]).paths == [str(photo)]
        monkeypatch.setattr(sys, "argv", ["imgconverter", "--input", str(tmp_workdir), str(photo)])
        with pytest.raises(SystemExit) as exc:
            imgconverter.main()
        assert exc.value.code == 2

    def test_files_converts_multiple_selected_files(self, rgb_image, tmp_workdir):
        first = tmp_workdir / "first.bmp"
        second = tmp_workdir / "second.bmp"
        rgb_image.save(first)
        rgb_image.save(second)
        out = tmp_workdir / "out"

        args = _build_parser().parse_args([
            "--files", str(first), str(second),
            "--output", str(out),
            "--format", "png",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_OK
        assert (out / "first.png").exists()
        assert (out / "second.png").exists()

    def test_output_and_report_expanduser(self, rgb_image, tmp_workdir, monkeypatch):
        import imgconverter

        home = tmp_workdir / "fake-home"
        home.mkdir()
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("HOME", str(home))
        source = tmp_workdir / "photo.bmp"
        rgb_image.save(source)

        args = _build_parser().parse_args([
            "--input", str(source),
            "--output", "~\\converted",
            "--report", "~\\batch.json",
            "--format", "png",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_OK
        assert (home / "converted" / "photo.png").exists()
        assert (home / "batch.json").exists()
        report = json.loads((home / "batch.json").read_text(encoding="utf-8"))
        assert report["schema_version"] == imgconverter.REPORT_SCHEMA_VERSION
        assert report["evidence_schema_version"] == imgconverter.PERFORMANCE_EVIDENCE_SCHEMA
        assert report["performance"]["memory"]["sampled"] is True
        assert report["files"][0]["evidence"]["dimensions"]["input"] == [200, 150]
        assert str(source) not in json.dumps(report)

    def test_progress_events_cover_static_and_animated_inputs(self, tmp_workdir, capsys):
        import imgconverter

        source_dir = tmp_workdir / "sources"
        source_dir.mkdir()
        static = source_dir / "static.bmp"
        Image.new("RGB", (8, 8), (20, 30, 40)).save(static)
        animated = source_dir / "animated.tiff"
        Image.new("RGB", (8, 8), (255, 0, 0)).save(
            animated,
            format="TIFF",
            save_all=True,
            append_images=[Image.new("RGB", (8, 8), (0, 0, 255))],
            duration=[40, 80],
            loop=0,
        )
        out = tmp_workdir / "out"
        args = _build_parser().parse_args([
            "--input", str(source_dir), "--output", str(out),
            "--format", "png", "--frames", "all", "--workers", "1",
            "--progress",
        ])

        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        events = [
            json.loads(line) for line in capsys.readouterr().err.splitlines()
            if line.startswith("{")
        ]
        starts = [event for event in events if event["event"] == "file_start"]
        dones = [event for event in events if event["event"] == "file_done"]
        assert exc.value.code == EXIT_OK
        assert {Path(event["file"]).name for event in starts} == {"static.bmp", "animated.tiff"}
        assert {Path(event["file"]).name for event in dones} == {"static.bmp", "animated.tiff"}
        assert all(event["total"] == 2 for event in starts + dones)
        assert {event["status"] for event in dones} == {"ok"}


class TestWhenDoneCLI:

    def test_when_done_is_skipped_when_cli_batch_has_failures(
        self, rgb_image, tmp_workdir, monkeypatch, capsys,
    ):
        import imgconverter

        good = tmp_workdir / "good.bmp"
        bad = tmp_workdir / "bad.bmp"
        rgb_image.save(good)
        bad.write_bytes(b"not an image")
        called = []
        monkeypatch.setattr(imgconverter, "_execute_when_done", lambda action: called.append(action))

        args = _build_parser().parse_args([
            "--input", str(tmp_workdir),
            "--output", str(tmp_workdir / "out"),
            "--format", "png",
            "--no-recursive",
            "--when-done", "close",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_PARTIAL_FAILURE
        assert called == []
        error = capsys.readouterr().err
        assert "skipped 'close'" in error
        assert "because 1 file failed" in error


class TestCLIBatchFeatures:

    def test_use_cache_skips_a_previous_conversion(self, rgb_image, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        source_dir = tmp_workdir / "source"
        source_dir.mkdir()
        source = source_dir / "photo.bmp"
        rgb_image.save(source)
        output_dir = tmp_workdir / "output"
        cache_dir = tmp_workdir / "cache"
        monkeypatch.setattr(imgconverter, "USER_CACHE_DIR", cache_dir)
        monkeypatch.setattr(imgconverter, "HASH_CACHE_PATH", cache_dir / "seen.sqlite")
        monkeypatch.setattr(imgconverter, "QUEUE_STATE_PATH", tmp_workdir / "queue.json")

        argv = [
            "--input", str(source_dir), "--output", str(output_dir),
            "--format", "png", "--workers", "1", "--use-cache",
        ]
        with pytest.raises(SystemExit) as first_exc:
            _run_cli(_build_parser().parse_args(argv))
        assert first_exc.value.code == EXIT_OK
        assert (output_dir / "photo.png").exists()
        capsys.readouterr()

        with pytest.raises(SystemExit) as second_exc:
            _run_cli(_build_parser().parse_args(argv))
        second_output = capsys.readouterr().out

        assert second_exc.value.code == EXIT_OK
        assert "[cache] skipping 1 files seen with this preset" in second_output
        assert (output_dir / "photo.png").exists()

    def test_clear_cache_removes_the_hash_database(self, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        cache_path = tmp_workdir / "cache" / "seen.sqlite"
        cache_path.parent.mkdir()
        cache_path.write_bytes(b"sqlite placeholder")
        monkeypatch.setattr(imgconverter, "HASH_CACHE_PATH", cache_path)
        monkeypatch.setattr(sys, "argv", ["imgconverter", "--clear-cache"])

        with pytest.raises(SystemExit) as exc:
            imgconverter.main()

        assert exc.value.code == EXIT_OK
        assert not cache_path.exists()
        assert "[cache] removed" in capsys.readouterr().out

    def test_sidecar_history_records_conversion_hashes_and_preset(
        self, rgb_image, tmp_workdir, monkeypatch,
    ):
        import hashlib
        import imgconverter

        source = tmp_workdir / "photo.bmp"
        rgb_image.save(source)
        output_dir = tmp_workdir / "output"
        monkeypatch.setattr(imgconverter, "QUEUE_STATE_PATH", tmp_workdir / "queue.json")
        args = _build_parser().parse_args([
            "--input", str(source), "--output", str(output_dir),
            "--format", "png", "--workers", "1", "--sidecar-history",
        ])

        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        output = output_dir / "photo.png"
        sidecar = output.with_suffix(output.suffix + ".imgconverter.json")
        payload = json.loads(sidecar.read_text(encoding="utf-8"))

        assert exc.value.code == EXIT_OK
        assert payload["version"] == imgconverter.APP_VERSION
        assert payload["src"] == str(source)
        assert payload["src_hash"] == hashlib.sha256(source.read_bytes()).hexdigest()
        assert payload["dst_hash"] == hashlib.sha256(output.read_bytes()).hexdigest()
        assert payload["preset"]["format"] == "png"
        assert payload["result"]["size_out"] == output.stat().st_size

    def test_dedup_skip_converts_only_the_largest_member(self, rgb_image, tmp_workdir, monkeypatch):
        import imgconverter

        source_dir = tmp_workdir / "source"
        source_dir.mkdir()
        smaller = source_dir / "smaller.bmp"
        larger = source_dir / "larger.bmp"
        Image.new("RGB", (20, 20), (10, 20, 30)).save(smaller)
        Image.new("RGB", (80, 80), (10, 20, 30)).save(larger)
        output_dir = tmp_workdir / "output"
        calls = []

        monkeypatch.setitem(sys.modules, "imagehash", types.ModuleType("imagehash"))
        monkeypatch.setattr(
            imgconverter,
            "_dedup_scan",
            lambda files: calls.append(list(files)) or [(smaller, larger, 0)],
        )
        monkeypatch.setattr(imgconverter, "QUEUE_STATE_PATH", tmp_workdir / "queue.json")
        args = _build_parser().parse_args([
            "--input", str(source_dir), "--output", str(output_dir),
            "--format", "png", "--workers", "1", "--dedup-skip",
        ])

        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_OK
        assert calls == [[larger, smaller]]
        assert not (output_dir / "smaller.png").exists()
        assert (output_dir / "larger.png").exists()


class TestBatchHistory:

    def test_history_record_summarizes_without_source_paths(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setenv("TEMP", str(tmp_workdir))
        src = tmp_workdir / "private" / "photo.bmp"
        dst = tmp_workdir / "out" / "photo.png"
        result = ConvertResult(
            src=src,
            dst=dst,
            success=True,
            size_before=4096,
            size_after=2048,
            elapsed=0.25,
        )

        record = imgconverter._build_batch_history_record(
            surface="cli",
            results=[result],
            options={"format": "png", "quality": 92, "workers": 2},
            preset_name="Archive",
            wall_seconds=0.5,
            report_path=tmp_workdir / "reports" / "batch.json",
            support_bundle_path=tmp_workdir / "support.zip",
        )
        blob = json.dumps(record)

        assert record["counts"] == {
            "total": 1,
            "converted": 1,
            "skipped": 0,
            "failed": 0,
            "failure_count": 0,
        }
        assert record["bytes"]["before"] == 4096
        assert record["bytes"]["after"] == 2048
        assert record["privacy"]["source_paths_stored"] is False
        assert str(src) not in blob
        assert "photo.bmp" not in blob
        assert record["artifacts"]["report"].startswith("<temp>")
        assert record["artifacts"]["support_bundle"].startswith("<temp>")

    def test_history_append_recovers_corrupt_file_and_updates_artifact(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setenv("TEMP", str(tmp_workdir))
        history_path = imgconverter.BATCH_HISTORY_PATH
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text("{not json", encoding="utf-8")
        record = imgconverter._build_batch_history_record(
            surface="gui",
            results=[
                ConvertResult(
                    src=tmp_workdir / "a.bmp",
                    dst=tmp_workdir / "out" / "a.png",
                    success=True,
                    size_before=100,
                    size_after=80,
                )
            ],
            options={"format": "png", "quality": 90},
        )

        ok, error = imgconverter._append_batch_history(record)
        assert ok is True
        assert error is None
        assert len(imgconverter._load_batch_history()) == 1
        backups = list(history_path.parent.glob(history_path.name + ".corrupt-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "{not json"

        updated = imgconverter._update_batch_history_artifact(
            record["id"],
            "support_bundle",
            tmp_workdir / "support.zip",
        )
        records = imgconverter._load_batch_history()

        assert updated is True
        assert records[0]["artifacts"]["support_bundle"].startswith("<temp>")

    def test_cli_conversion_appends_redacted_history(self, rgb_image, tmp_workdir):
        import imgconverter

        src = tmp_workdir / "photo.bmp"
        out = tmp_workdir / "out"
        report = tmp_workdir / "history-report.json"
        rgb_image.save(src)

        args = _build_parser().parse_args([
            "--input", str(src),
            "--output", str(out),
            "--format", "png",
            "--report", str(report),
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        records = imgconverter._load_batch_history()
        blob = json.dumps(records)

        assert exc.value.code == EXIT_OK
        assert len(records) == 1
        assert records[0]["surface"] == "cli"
        assert records[0]["counts"]["converted"] == 1
        assert records[0]["artifacts"]["report"]
        assert str(src) not in blob
        assert "photo.bmp" not in blob

    def test_cli_history_prints_redacted_payload(self, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        record = imgconverter._build_batch_history_record(
            surface="cli",
            results=[
                ConvertResult(
                    src=tmp_workdir / "private" / "source.bmp",
                    dst=tmp_workdir / "out" / "source.png",
                    success=True,
                    size_before=64,
                    size_after=32,
                )
            ],
            options={"format": "png", "quality": 92},
            report_path=tmp_workdir / "report.json",
        )
        ok, _error = imgconverter._append_batch_history(record)
        assert ok is True

        monkeypatch.setattr(sys, "argv", ["imgconverter", "--history"])
        with pytest.raises(SystemExit) as exc:
            imgconverter.main()
        output = capsys.readouterr().out
        payload = json.loads(output)

        assert exc.value.code == EXIT_OK
        assert payload["schema_version"] == imgconverter.BATCH_HISTORY_SCHEMA
        assert payload["records"][0]["id"] == record["id"]
        assert str(tmp_workdir) not in output
        assert "source.bmp" not in output


class TestShellIntegration:
    """Verify generated shell entries route files through --files."""

    def test_linux_desktop_entry_uses_file_selection(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Linux")
        monkeypatch.setattr(imgconverter.Path, "home", classmethod(lambda cls: tmp_workdir))
        monkeypatch.setattr(imgconverter.sys, "executable", str(tmp_workdir / "Python Folder" / "python"))
        monkeypatch.setattr(imgconverter, "__file__", str(tmp_workdir / "App Folder" / "imgconverter.py"))

        assert _install_shell_integration(False) == EXIT_OK
        desktop = tmp_workdir / ".local" / "share" / "applications" / "imgconverter.desktop"
        text = desktop.read_text(encoding="utf-8")
        exec_line = next(line for line in text.splitlines() if line.startswith("Exec="))
        assert "--files %F" in exec_line
        assert exec_line.startswith("Exec=\"")
        assert "Python Folder" in exec_line
        assert "App Folder" in exec_line

    def test_linux_desktop_entry_includes_selected_preset(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Linux")
        monkeypatch.setattr(imgconverter.Path, "home", classmethod(lambda cls: tmp_workdir))

        assert _install_shell_integration(False, preset_name="Web Optimized") == EXIT_OK
        desktop = tmp_workdir / ".local" / "share" / "applications" / "imgconverter.desktop"
        exec_line = next(
            line for line in desktop.read_text(encoding="utf-8").splitlines()
            if line.startswith("Exec=")
        )
        assert '--preset "Web Optimized"' in exec_line

    def test_windows_registry_commands_use_files_and_directory_paths(self, monkeypatch):
        import imgconverter

        values = {}

        class Key:
            def __init__(self, name):
                self.name = name

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class FakeWinreg:
            HKEY_CURRENT_USER = object()
            REG_SZ = 1
            KEY_SET_VALUE = 2

            @staticmethod
            def CreateKeyEx(root, key, reserved, access):
                return Key(key)

            @staticmethod
            def SetValueEx(key, name, reserved, typ, value):
                values[(key.name, name)] = value

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Windows")
        monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)

        assert _install_shell_integration(False) == EXIT_OK
        assert '--files "%1"' in values[(r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter\command", "")]
        assert values[(r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter", "MultiSelectModel")] == "Player"
        assert '--input "%1"' in values[(r"Software\Classes\Directory\shell\ImgConverter\command", "")]

    def test_windows_registry_commands_include_selected_preset(self, monkeypatch):
        import imgconverter

        values = {}

        class Key:
            def __init__(self, name):
                self.name = name

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class FakeWinreg:
            HKEY_CURRENT_USER = object()
            REG_SZ = 1
            KEY_SET_VALUE = 2

            @staticmethod
            def CreateKeyEx(root, key, reserved, access):
                return Key(key)

            @staticmethod
            def SetValueEx(key, name, reserved, typ, value):
                values[(key.name, name)] = value

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Windows")
        monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)

        assert _install_shell_integration(False, preset_name="Archive Quality") == EXIT_OK
        command = values[(r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter\command", "")]
        assert '--preset "Archive Quality"' in command

    def test_windows_shell_state_checks_image_scoped_registration(self, monkeypatch):
        import imgconverter

        opened = []

        class Key:
            def Close(self):
                return None

        class FakeWinreg:
            HKEY_CURRENT_USER = object()
            KEY_READ = 1

            @staticmethod
            def OpenKey(root, key, reserved, access):
                opened.append(key)
                if "SystemFileAssociations\\image\\shell" in key:
                    return Key()
                raise FileNotFoundError(key)

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Windows")
        monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)
        dialog = imgconverter.ShellIntegrationDialog()
        try:
            assert opened == [r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter"]
            assert "currently installed" in dialog.status_label.text()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_shell_file_command_quotes_single_path_in_preview(self, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Windows")
        monkeypatch.setattr(imgconverter.sys, "executable", r"C:\Python Folder\python.exe")
        monkeypatch.setattr(imgconverter, "__file__", r"C:\App Folder\imgconverter.py")
        dialog = imgconverter.ShellIntegrationDialog()
        try:
            assert '--files "%1"' in dialog.cmd_view.toPlainText()
            assert "--files %*" not in dialog.cmd_view.toPlainText()
            index = dialog.preset_combo.findText("Web Optimized")
            assert index >= 0
            dialog.preset_combo.setCurrentIndex(index)
            assert '--preset "Web Optimized"' in dialog.cmd_view.toPlainText()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_linux_shell_preview_uses_desktop_file_arguments(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Linux")
        monkeypatch.setattr(imgconverter.sys, "executable", str(tmp_workdir / "Python Folder" / "python"))
        monkeypatch.setattr(imgconverter, "__file__", str(tmp_workdir / "App Folder" / "imgconverter.py"))
        dialog = imgconverter.ShellIntegrationDialog()
        try:
            preview = dialog.cmd_view.toPlainText()
            assert "--files %F" in preview
            assert "--input %F" in preview
            assert '"%1"' not in preview
            index = dialog.preset_combo.findText("Web Optimized")
            dialog.preset_combo.setCurrentIndex(index)
            assert '--preset "Web Optimized"' in dialog.cmd_view.toPlainText()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_macos_shell_preview_uses_automator_arguments(self, tmp_workdir, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(imgconverter.sys, "executable", str(tmp_workdir / "Python Folder" / "python"))
        monkeypatch.setattr(imgconverter, "__file__", str(tmp_workdir / "App Folder" / "imgconverter.py"))
        dialog = imgconverter.ShellIntegrationDialog()
        try:
            preview = dialog.cmd_view.toPlainText()
            assert '--files "$@"' in preview
            assert '--input "$@"' in preview
            assert '"%1"' not in preview
            index = dialog.preset_combo.findText("Web Optimized")
            dialog.preset_combo.setCurrentIndex(index)
            assert "--preset 'Web Optimized'" in dialog.cmd_view.toPlainText()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_linux_install_permission_error_returns_input_error(self, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Linux")
        monkeypatch.setattr(imgconverter.Path, "home", classmethod(lambda cls: tmp_workdir))

        def deny_mkdir(self, *args, **kwargs):
            raise PermissionError("permission denied")

        monkeypatch.setattr(imgconverter.Path, "mkdir", deny_mkdir)

        assert _install_shell_integration(False) == imgconverter.EXIT_INPUT_ERROR
        assert "permission denied" in capsys.readouterr().err

    def test_linux_uninstall_permission_error_returns_input_error(self, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Linux")
        monkeypatch.setattr(imgconverter.Path, "home", classmethod(lambda cls: tmp_workdir))

        def deny_unlink(self, *args, **kwargs):
            raise PermissionError("permission denied")

        monkeypatch.setattr(imgconverter.Path, "unlink", deny_unlink)

        assert _install_shell_integration(True) == imgconverter.EXIT_INPUT_ERROR
        assert "removal failed" in capsys.readouterr().err

    def test_windows_uninstall_permission_error_returns_input_error(self, monkeypatch, capsys):
        import imgconverter

        class FakeWinreg:
            HKEY_CURRENT_USER = object()

            @staticmethod
            def DeleteKey(root, key):
                raise PermissionError("registry access denied")

        monkeypatch.setattr(imgconverter.platform, "system", lambda: "Windows")
        monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)

        assert _install_shell_integration(True) == imgconverter.EXIT_INPUT_ERROR
        assert "registry access denied" in capsys.readouterr().err

    def test_shell_dialog_surfaces_unexpected_installer_error(self, monkeypatch, qtbot):
        import imgconverter

        monkeypatch.setattr(
            imgconverter,
            "_install_shell_integration",
            lambda uninstall=False, **kwargs: (_ for _ in ()).throw(RuntimeError("installer exploded")),
        )
        dialog = imgconverter.ShellIntegrationDialog()
        try:
            dialog._install()
            qtbot.waitUntil(lambda: "installer exploded" in dialog.result_label.text())
            assert dialog.install_btn.isEnabled() or dialog.uninstall_btn.isEnabled()
        finally:
            dialog.close()
            dialog.deleteLater()


# ── 2. Preset loading ────────────────────────────────────────────────────────


class TestC2PAVerification:

    def test_sdk_reader_closes_when_manifest_parsing_fails(self, tmp_workdir, monkeypatch):
        import imgconverter

        state = {"closed": False}

        class Reader:
            @staticmethod
            def try_create(_path):
                return Reader()

            def json(self):
                raise RuntimeError("manifest read failed")

            def close(self):
                state["closed"] = True

        monkeypatch.setattr(imgconverter, "HAS_C2PA_PYTHON", True)
        monkeypatch.setattr(imgconverter, "_c2pa_mod", types.SimpleNamespace(Reader=Reader))

        result = imgconverter._verify_c2pa_sdk(tmp_workdir / "marked.jpg")

        assert result["status"] == "not-verified"
        assert state["closed"] is True

    def test_sdk_report_names_a_c2pa_2_claim_generator(self, tmp_workdir, monkeypatch):
        import imgconverter

        manifest = {"active_manifest": "m", "manifests": {"m": {"claim_generator_info": [
            {"name": "Camera App", "version": "2.1"}, {"name": "c2pa-rs"}]}}}

        class Reader:
            @staticmethod
            def try_create(_path):
                return Reader()

            def json(self):
                return json.dumps(manifest)

            def get_validation_state(self):
                return "Valid"

        monkeypatch.setattr(imgconverter, "_c2pa_mod", types.SimpleNamespace(Reader=Reader))

        result = imgconverter._verify_c2pa_sdk(tmp_workdir / "marked.jpg")

        assert result == {"status": "verified", "claim_generator": "Camera App/2.1 c2pa-rs", "manifest_count": 1}


def _advanced_preset_payload():
    return {
        "schema_version": 2,
        "format": "avif",
        "quality": 77,
        "progressive": True,
        "chroma_420": True,
        "lossless": True,
        "srgb": True,
        "resize": "scale:50",
        "no_structure": True,
        "template": "{rel_dir}/{stem}_{seq:###}",
        "avif_speed": 3,
        "avif_codec": "svt",
        "watermark": "Demo|bottom-right|0.6",
        "canvas": "1920x1080",
        "canvas_bg": "#101010",
        "background": "#fafafa",
        "exclude": ["cache/**", "*.tmp"],
        "max_file_size": "500MB",
        "target_kb": 200,
        "target_psnr": 40,
        "only_if_smaller": 25,
        "xmp_sidecar": True,
        "sidecar_history": True,
        "strip_metadata": True,
        "dpi": 300,
        "icc": "sRGB",
        "recompress": True,
        "png_lossy": True,
        "frames": "all",
        "tone_map": "hable",
        "tiff_compression": "deflate",
        "png_level": 9,
    }


class _FakeCheck:
    def __init__(self):
        self.checked = None

    def setChecked(self, value):
        self.checked = bool(value)


class _FakeValue:
    def __init__(self):
        self.value = None

    def setValue(self, value):
        self.value = value

    def setCurrentIndex(self, value):
        self.value = value


class _FakeLine:
    def __init__(self):
        self.text = None

    def setText(self, value):
        self.text = value


class _FakePresetWindow:
    def __init__(self):
        for attr in (
            "progressive_jpeg_chk", "lossless_webp_chk", "chroma_chk", "srgb_chk",
            "inplace_chk", "skip_existing_chk", "xmp_sidecar_chk", "recompress_chk",
            "png_lossy_chk", "strip_meta_chk", "meta_chk", "structure_chk",
            "recursive_chk", "resize_chk", "only_if_smaller_chk", "verify_quality_chk",
            "jpegli_chk",
        ):
            setattr(self, attr, _FakeCheck())
        for attr in (
            "fmt_combo", "quality_slider", "workers_spin", "resize_combo",
            "resize_spin", "tiff_comp_combo", "png_level_spin", "dpi_spin",
            "avif_speed_spin", "avif_codec_combo", "frames_combo",
            "tone_map_combo", "only_if_smaller_spin", "target_kb_spin",
            "target_psnr_spin", "target_ssim2_spin", "meta_combo",
        ):
            setattr(self, attr, _FakeValue())
        for attr in (
            "prefix_edit", "suffix_edit", "template_edit", "icc_edit",
            "watermark_edit", "canvas_edit", "canvas_bg_edit", "background_edit", "exclude_edit",
            "max_file_size_edit",
        ):
            setattr(self, attr, _FakeLine())


class TestAvifEncoders:
    """Only the AVIF encoders this Pillow build has are offered. Pillow's own wheels carry aom alone."""

    def test_the_encoders_are_the_ones_pillow_reports(self):
        import imgconverter

        if not imgconverter.HAS_AVIF:
            pytest.skip("no AVIF in this Pillow")
        from PIL import _avif

        expected = tuple(name for name in ("aom", "rav1e", "svt") if _avif.encoder_codec_available(name))
        assert imgconverter._avif_encoders() == expected

    def test_a_missing_encoder_falls_back_with_a_note(self, tmp_path, monkeypatch):
        import imgconverter

        if not imgconverter.HAS_AVIF:
            pytest.skip("no AVIF in this Pillow")
        monkeypatch.setattr(imgconverter, "_avif_encoders", lambda: ("aom",))
        src = tmp_path / "a.png"
        Image.new("RGB", (64, 48), "teal").save(src)
        result = imgconverter.convert_file(
            src, tmp_path / "out", opts=imgconverter.ConvertOptions(fmt="avif", avif_codec="rav1e"))
        assert result.success, result.error
        assert any("rav1e isn't in this Pillow build" in warning for warning in result.warnings)

    def test_the_cli_stops_before_the_batch(self, tmp_path, monkeypatch, capsys):
        import imgconverter

        monkeypatch.setattr(imgconverter, "_avif_encoders", lambda: ("aom",))
        (tmp_path / "in").mkdir()
        Image.new("RGB", (64, 48), "teal").save(tmp_path / "in" / "a.png")
        args = _build_parser().parse_args([
            "--input", str(tmp_path / "in"), "--output", str(tmp_path / "out"),
            "--format", "avif", "--avif-codec", "svt"])
        with pytest.raises(SystemExit) as stop:
            imgconverter._run_cli(args)
        assert stop.value.code == imgconverter.EXIT_DEP_MISSING
        assert "--avif-codec svt" in capsys.readouterr().err
        assert not list((tmp_path / "out").rglob("*.avif"))

    def test_a_preset_naming_a_missing_encoder_loads_as_auto(self, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter, "_avif_encoders", lambda: ("aom",))
        fake = _FakePresetWindow()
        notes = []
        fake._log = notes.append
        imgconverter._apply_preset_to_gui_controls(fake, _advanced_preset_payload())
        assert fake.avif_codec_combo.value == 0
        assert any("svt" in note for note in notes)


class TestPresets:
    """Verify list_presets returns built-in presets and can merge user presets."""

    def test_builtin_presets_present(self):
        presets = list_presets()
        for name in PRESETS:
            assert name in presets, f"Built-in preset {name!r} missing from list_presets()"

    def test_builtin_preset_keys(self):
        presets = list_presets()
        wo = presets["Web Optimized"]
        assert wo["quality"] == 80
        assert wo.get("progressive_jpeg") is True or wo.get("progressive") is True

    def test_user_preset_from_file(self, tmp_workdir, monkeypatch):
        """Drop a JSON file into a mocked USER_PRESET_DIR and verify merge."""
        import imgconverter
        fake_preset_dir = tmp_workdir / "presets"
        fake_preset_dir.mkdir()
        preset = {"name": "My Custom", "fmt": 2, "quality": 70}
        (fake_preset_dir / "my-custom.json").write_text(json.dumps(preset))

        monkeypatch.setattr(imgconverter, "USER_PRESET_DIR", fake_preset_dir)
        presets = list_presets()
        assert "My Custom" in presets
        assert presets["My Custom"]["quality"] == 70

    def test_advanced_preset_normalizes_cli_and_gui_shapes(self):
        import imgconverter

        preset = _advanced_preset_payload()
        norm = imgconverter.normalize_preset(preset)

        assert norm["schema_version"] == 2
        assert norm["format"] == "avif"
        assert norm["fmt"] == 4
        assert norm["resize"] == "scale:50"
        assert norm["exclude"] == ["cache/**", "*.tmp"]
        assert norm["max_file_size"] == "500MB"
        assert norm["target_kb"] == 200.0
        assert norm["target_psnr"] == 40.0
        assert norm["xmp_sidecar"] is True
        assert norm["sidecar_history"] is True
        assert norm["strip_metadata"] is True

    def test_cli_preset_applies_advanced_options(self):
        import imgconverter

        args = _build_parser().parse_args(["--input", "/photos"])
        imgconverter._apply_preset_to_args(args, _advanced_preset_payload())

        assert args.format == "avif"
        assert args.template == "{rel_dir}/{stem}_{seq:###}"
        assert args.avif_speed == 3
        assert args.avif_codec == "svt"
        assert args.watermark == "Demo|bottom-right|0.6"
        assert args.canvas == "1920x1080"
        assert args.canvas_bg == "#101010"
        assert args.background == "#fafafa"
        assert args.exclude == ["cache/**", "*.tmp"]
        assert args.max_file_size == "500MB"
        assert args.target_kb == 200.0
        assert args.target_psnr == 40.0
        assert args.xmp_sidecar is True
        assert args.sidecar_history is True
        assert args.strip_metadata is True
        assert args.no_structure is True
        assert args.resize == "scale:50"

    def test_gui_preset_applies_advanced_controls(self, monkeypatch):
        import imgconverter

        monkeypatch.setattr(imgconverter, "_avif_encoders", lambda: ("aom", "rav1e", "svt"))
        fake = _FakePresetWindow()
        imgconverter._apply_preset_to_gui_controls(fake, _advanced_preset_payload())

        assert fake.fmt_combo.value == 4
        assert fake.quality_slider.value == 77
        assert fake.template_edit.text == "{rel_dir}/{stem}_{seq:###}"
        assert fake.avif_speed_spin.value == 3
        assert fake.avif_codec_combo.value == 3
        assert fake.watermark_edit.text == "Demo|bottom-right|0.6"
        assert fake.canvas_edit.text == "1920x1080"
        assert fake.canvas_bg_edit.text == "#101010"
        assert fake.background_edit.text == "#fafafa"
        assert fake.exclude_edit.text == "cache/**; *.tmp"
        assert fake.max_file_size_edit.text == "500MB"
        assert fake.target_kb_spin.value == 200
        assert fake.target_psnr_spin.value == 40.0
        assert fake.xmp_sidecar_chk.checked is True
        assert fake.meta_combo.value == 3
        assert fake.structure_chk.checked is False
        assert fake.resize_chk.checked is True
        assert fake.resize_combo.value == 1
        assert fake.resize_spin.value == 50


# ── 3. Watermark ──────────────────────────────────────────────────────────────


class TestWatermark:

    def test_watermark_text_changes_pixels(self, rgb_image, tmp_workdir):
        """Converting with a watermark spec should produce output whose pixels
        differ from a plain conversion."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)

        out_plain = tmp_workdir / "plain"
        r_plain = convert_file(src, out_plain, fmt="png")
        assert r_plain.success

        out_wm = tmp_workdir / "wm"
        r_wm = convert_file(src, out_wm, fmt="png", watermark="SAMPLE|center|0.8")
        assert r_wm.success

        with Image.open(r_plain.dst) as a, Image.open(r_wm.dst) as b:
            _get = getattr(Image.Image, "get_flattened_data", Image.Image.getdata)
            assert list(_get(a.convert("RGB"))) != list(_get(b.convert("RGB"))), \
                "Watermark should alter pixels"

    def test_watermark_warning_emitted(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", watermark="(C) Test|bottom-right|0.6")
        assert result.success
        assert any("watermark" in w for w in result.warnings)

    def test_watermark_text_measurement_uses_tiny_probe(self, monkeypatch):
        import imgconverter

        calls = []
        real_image_module = imgconverter._Image_module_alias()

        class ImageProxy:
            @staticmethod
            def new(*args, **kwargs):
                calls.append(args[1])
                return real_image_module.new(*args, **kwargs)

        monkeypatch.setattr(imgconverter, "_Image_module_alias", lambda: ImageProxy)
        imgconverter._apply_watermark(Image.new("RGB", (1200, 800)), "Sample text|center|0.5")

        assert calls[0] == (1, 1)


# ── 4. Canvas resize ─────────────────────────────────────────────────────────


class TestCanvas:

    def test_parse_canvas_valid(self):
        assert _parse_canvas("1920x1080") == (1920, 1080)
        assert _parse_canvas("640X480") == (640, 480)

    def test_parse_canvas_invalid(self):
        assert _parse_canvas(None) is None
        assert _parse_canvas("") is None
        assert _parse_canvas("notaspec") is None
        assert _parse_canvas("12x") is None

    def test_canvas_changes_output_dims(self, rgb_image, tmp_workdir):
        """Canvas 400x400 on a 200x150 source should produce a 400x400 image."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", canvas=(400, 400))
        assert result.success
        with Image.open(result.dst) as img:
            assert img.size == (400, 400)
        assert any("canvas" in w for w in result.warnings)


# ── 5. Tone mapping ──────────────────────────────────────────────────────────


class TestToneMapping:

    def test_a_deep_gray_scan_is_not_hdr(self, tmp_workdir):
        """16 bits of depth don't make a picture HDR, so its values stay as they are."""
        src = tmp_workdir / "scan.tiff"
        Image.new("I;16", (80, 60), 40000).save(src)
        result = convert_file(src, tmp_workdir / "out", fmt="png", tone_map="reinhard")
        assert result.success
        assert any("isn't stored as HDR" in w for w in result.warnings)
        with Image.open(result.dst) as image:
            assert image.mode == "I;16" and image.getpixel((40, 30)) == 40000

    def test_tonemap_no_op_on_normal_image(self, rgb_image, tmp_workdir):
        """An 8-bit RGB should not trigger HDR warnings."""
        src = tmp_workdir / "normal.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", tone_map="reinhard")
        assert result.success
        assert not any("hdr" in w for w in result.warnings)


# ── 5b. High bit-depth output caveats ───────────────────────────────────────


class TestHighBitDepthOutput:

    def test_avif_warns_instead_of_claiming_high_bit_depth(self, tmp_workdir, monkeypatch):
        import imgconverter
        if not imgconverter.HAS_AVIF:
            pytest.skip("AVIF unavailable")

        src = tmp_workdir / "src.heic"
        src.write_bytes(b"placeholder")

        def fake_open_image(path):
            return Image.new("RGB", (16, 16), (120, 40, 20)), {"bit_depth": 10}

        monkeypatch.setattr(imgconverter, "_open_image", fake_open_image)
        result = convert_file(src, tmp_workdir / "out", fmt="avif")

        assert result.success
        assert any("8-bit" in w and "JPEG XL" in w for w in result.warnings)
        assert not any("avif:" in w and "preserving" in w for w in result.warnings)


# ── 5b. Selective metadata stripping ────────────────────────────────────────


class TestSelectiveMetadataStripping:

    def _build_gps_jpeg(self, path):
        from PIL.TiffImagePlugin import IFDRational
        img = Image.new("RGB", (40, 30), (100, 150, 200))
        exif = img.getexif()
        exif[0x010F] = "TestMake"
        exif[0x0110] = "TestModel"
        exif[0x8298] = "Copyright 2026"
        gps_ifd = exif.get_ifd(0x8825)
        gps_ifd[0x0001] = "N"
        gps_ifd[0x0002] = (IFDRational(40), IFDRational(26), IFDRational(46))
        gps_ifd[0x0003] = "W"
        gps_ifd[0x0004] = (IFDRational(74), IFDRational(0), IFDRational(21))
        exif[0x8825] = gps_ifd
        img.save(path, "JPEG", exif=exif.tobytes(), quality=92)

    def test_strip_gps_preserves_copyright_and_make(self, tmp_workdir):
        src = tmp_workdir / "gps.jpg"
        self._build_gps_jpeg(src)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            convert_to_srgb=True,
            strip_fields=frozenset({"gps"}),
        )
        assert result.success
        with Image.open(result.dst) as out_img:
            out_exif = out_img.getexif()
            assert out_exif.get(0x8298) == "Copyright 2026"
            assert out_exif.get(0x010F) == "TestMake"
            assert 0x8825 not in out_exif

    def test_strip_gps_device_removes_make_model(self, tmp_workdir):
        src = tmp_workdir / "gps_device.jpg"
        self._build_gps_jpeg(src)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            convert_to_srgb=True,
            strip_fields=frozenset({"gps", "device"}),
        )
        assert result.success
        with Image.open(result.dst) as out_img:
            out_exif = out_img.getexif()
            assert out_exif.get(0x8298) == "Copyright 2026"
            assert out_exif.get(0x010F) is None
            assert out_exif.get(0x0110) is None
            assert 0x8825 not in out_exif

    def test_strip_all_removes_everything(self, tmp_workdir):
        src = tmp_workdir / "full.jpg"
        self._build_gps_jpeg(src)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            preserve_metadata=False,
            strip_fields=frozenset({"all"}),
        )
        assert result.success
        with Image.open(result.dst) as out_img:
            assert not out_img.getexif()

    def test_malformed_exif_is_omitted_and_reported(self, rgb_image, tmp_workdir, monkeypatch):
        """Selective stripping must fail closed when the EXIF parser fails."""
        import imgconverter

        src = tmp_workdir / "malformed.jpg"
        exif = rgb_image.getexif()
        exif[0x010F] = "TestCamera"
        rgb_image.save(src, "JPEG", quality=92, exif=exif.tobytes())
        monkeypatch.setattr(imgconverter, "_strip_exif_fields", lambda *_args: None)

        result = convert_file(
            src,
            tmp_workdir / "out",
            fmt="jpeg",
            convert_to_srgb=True,
            strip_fields=frozenset({"gps"}),
        )

        assert result.success
        assert any("EXIF strip failed" in warning for warning in result.warnings)
        assert not any("selectively stripped" in warning for warning in result.warnings)
        with Image.open(result.dst) as out_img:
            assert not out_img.getexif()

    def test_malformed_exif_helper_returns_none(self):
        assert _strip_exif_fields(b"not-valid-exif", frozenset({"gps"})) is None

    def test_cli_flags_parse_strip_gps_and_device(self):
        from imgconverter import _build_parser
        args = _build_parser().parse_args([
            "-i", "/photos", "--strip-gps", "--strip-device",
        ])
        assert args.strip_gps is True
        assert args.strip_device is True
        assert args.strip_metadata is False


# ── 6. Quality targeting ─────────────────────────────────────────────────────


class TestQualityTargeting:

    def test_build_quality_mode_target_kb(self):
        args = types.SimpleNamespace(target_kb=150, target_psnr=None, target_ssimulacra2=None)
        assert _build_quality_mode(args) == ("target-kb", 150.0)

    def test_build_quality_mode_ssimulacra2(self):
        args = types.SimpleNamespace(target_kb=None, target_psnr=None, target_ssimulacra2=70.0)
        assert _build_quality_mode(args) == ("target-ssimulacra2", 70.0)

    def test_build_quality_mode_none(self):
        args = types.SimpleNamespace(target_kb=None, target_psnr=None, target_ssimulacra2=None)
        assert _build_quality_mode(args) is None

    def test_target_kb_produces_near_target(self, rgb_image, tmp_workdir):
        """--target-kb should binary-search to land roughly near the target size."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        target_kb = 5.0
        result = convert_file(
            src, out, fmt="jpeg",
            quality_mode=("target-kb", target_kb),
        )
        assert result.success
        actual_kb = result.size_after / 1024.0
        # Allow a generous tolerance — binary search does 8 iterations on a
        # tiny synthetic image so it won't nail the target exactly.
        assert actual_kb < target_kb * 3, (
            f"Output {actual_kb:.1f} KB is way above {target_kb} KB target"
        )
        assert any("quality-mode" in w for w in result.warnings)

    def test_target_kb_measures_the_file_it_writes(self, tmp_workdir):
        import numpy as np
        from PIL import Image

        noise = np.random.default_rng(3).integers(0, 256, (300, 400, 3), dtype=np.uint8)
        src = tmp_workdir / "grainy.bmp"
        Image.fromarray(noise, "RGB").save(src)
        result = convert_file(
            src, tmp_workdir / "out", fmt="jpeg", quality_mode=("target-kb", 200.0),
            preserve_metadata=False, use_exiftool=False,
        )
        assert result.success, result.error
        note = next(w for w in result.warnings if "quality-mode" in w)
        assert f"size={result.size_after}B" in note

    def test_target_kb_counts_the_tags_exiftool_copies(self, tmp_workdir):
        """A KB is 1,000 bytes, and IPTC keywords ExifTool adds after the search count."""
        import numpy as np
        import imgconverter

        if not imgconverter.HAS_EXIFTOOL:
            pytest.skip("ExifTool isn't installed")
        noise = np.random.default_rng(5).integers(0, 256, (240, 320, 3), dtype=np.uint8)
        src = tmp_workdir / "tagged.jpg"
        Image.fromarray(noise, "RGB").save(src, quality=95)
        keywords = [f"-IPTC:Keywords={i:03d}" + "k" * 60 for i in range(150)]  # about 10 KB
        assert imgconverter._run_exiftool(["-overwrite_original", *keywords, str(src)]).returncode == 0
        result = convert_file(src, tmp_workdir / "out", fmt="jpeg", quality_mode=("target-kb", 60.0))
        assert result.success, result.error
        assert result.size_after <= 60_000, result.warnings
        note = next(w for w in result.warnings if "quality-mode" in w)
        assert f"size={result.size_after}B" in note and "not achieved" not in note

    def test_size_target_fits_an_upload_form(self, tmp_workdir):
        """A form's range and pixels (12-20 KB at 140x60), and shrinking when quality can't."""
        import numpy as np

        noise = np.random.default_rng(7).integers(0, 256, (400, 600, 3), dtype=np.uint8)
        src = tmp_workdir / "signature.png"
        Image.fromarray(noise, "RGB").save(src)
        result = convert_file(src, tmp_workdir / "form", fmt="jpeg", quality_mode=("target-kb", 20.0),
                              target_kb_min=12.0, canvas=(140, 60), canvas_fit="crop")
        assert result.success, result.error
        with Image.open(result.dst) as image:
            assert image.size == (140, 60)
        assert 12_000 <= result.size_after <= 20_000, result.warnings

        big = tmp_workdir / "big.png"
        Image.fromarray(np.random.default_rng(8).integers(0, 256, (600, 800, 3), dtype=np.uint8), "RGB").save(big)
        result = convert_file(big, tmp_workdir / "shrunk", fmt="jpeg", quality_mode=("target-kb", 100.0))
        assert result.success, result.error
        assert result.size_after <= 100_000, result.warnings
        assert any("scaled from 800x600" in w for w in result.warnings), result.warnings

    def test_target_ssimulacra2_binary_search(self, tmp_workdir):
        """--target-ssimulacra2 should binary-search and produce a quality-mode warning."""
        img = Image.new("RGB", (128, 128))
        for x in range(128):
            for y in range(128):
                img.putpixel((x, y), (x * 2, y * 2, (x + y) % 256))
        src = tmp_workdir / "src.bmp"
        img.save(src)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            quality_mode=("target-ssimulacra2", 50.0),
        )
        assert result.success
        assert any("quality-mode" in w for w in result.warnings)

    def test_ssimulacra2_score_identical_images(self):
        """Identical images should score 100."""
        img = Image.new("RGB", (64, 64), (128, 64, 200))
        assert _ssimulacra2_score(img, img) == 100.0

    def test_ssimulacra2_score_size_mismatch(self):
        """Different-sized images return 0."""
        a = Image.new("RGB", (64, 64), (128, 64, 200))
        b = Image.new("RGB", (32, 32), (128, 64, 200))
        assert _ssimulacra2_score(a, b) == 0.0

    def test_ssimulacra2_score_tiny_image(self):
        """Images smaller than 8px return 0 without crashing."""
        img = Image.new("RGB", (4, 4), (128, 64, 200))
        assert _ssimulacra2_score(img, img) == 0.0

    def test_estimate_output_size_known_formats(self):
        """Known formats use their documented compression factors."""
        assert _estimate_output_size(10000, "jpeg") == 8000
        assert _estimate_output_size(10000, "avif") == 5000
        assert _estimate_output_size(10000, "jxl") == 4500
        assert _estimate_output_size(10000, "png") == 12000

    def test_estimate_output_size_unknown_format(self):
        """Unknown format falls back to 1.0 factor."""
        assert _estimate_output_size(10000, "xyz") == 10000


# ── 7. Only-if-smaller ────────────────────────────────────────────────────────


    def test_search_keeps_a_later_try_that_meets_the_target(self, rgb_image, monkeypatch):
        """The first try missing the target used to be kept over every later one that met it."""
        import io
        import imgconverter

        class Probe:
            tried = []

            def save(self, buf, fmt, **kwargs):
                self.tried.append(kwargs["quality"])
                rgb_image.save(buf, fmt, **kwargs)

        monkeypatch.setattr(imgconverter, "_ssimulacra2_score", lambda a, b: float(a.tried[-1]))
        quality, _size, score = imgconverter._binary_search_quality(
            Probe(), "JPEG", 80.0, "target-ssimulacra2", {"subsampling": 0})
        assert quality >= 80 and score >= 80.0

        noisy = Image.effect_noise((160, 120), 60).convert("RGB")

        def size_at(q):
            buf = io.BytesIO()
            noisy.save(buf, "JPEG", quality=q, subsampling=0)
            return buf.tell()

        assert size_at(72) > size_at(60)
        limit_kb = size_at(60) / 1000
        quality, size, _kb = imgconverter._binary_search_quality(
            noisy, "JPEG", limit_kb, "target-kb", {"subsampling": 0})
        assert size <= limit_kb * 1000 and quality == 60

    def test_search_stops_once_the_score_is_close_enough(self, rgb_image, monkeypatch):
        """A score inside [target, target + 5] ends the search; more tries buy nothing."""
        import imgconverter

        class Probe:
            tried = []

            def save(self, buf, fmt, **kwargs):
                self.tried.append(kwargs["quality"])
                rgb_image.save(buf, fmt, **kwargs)

        probe = Probe()
        monkeypatch.setattr(imgconverter, "_ssimulacra2_score", lambda a, b: float(a.tried[-1]))
        stats = {}
        quality, _size, score = imgconverter._binary_search_quality(
            probe, "JPEG", 60.0, "target-ssimulacra2", {"subsampling": 0}, stats=stats)
        assert probe.tried == [72, 60]
        assert (quality, score, stats["tries"]) == (60, 60.0, 2)

    @pytest.mark.parametrize("score, sampling", [(55.0, 2), (80.0, 0)])
    def test_low_scoring_jpeg_target_switches_to_420(self, tmp_workdir, monkeypatch, score, sampling):
        """Below a score of 60, 4:2:0 gives the smaller file at the same score."""
        import imgconverter
        from PIL import JpegImagePlugin
        noise = Image.effect_noise((160, 120), 60)
        img = Image.merge("RGB", [noise, noise.point(lambda v: v * 7 % 256), noise.point(lambda v: v * 13 % 256)])
        src = tmp_workdir / "src.png"
        img.save(src)
        monkeypatch.setattr(imgconverter, "_ssimulacra2_score", lambda a, b: score)
        result = convert_file(src, tmp_workdir / "out", fmt="jpeg",
                              quality_mode=("target-ssimulacra2", 50.0))
        assert result.success
        with Image.open(result.dst) as out:
            assert JpegImagePlugin.get_sampling(out) == sampling
        note = next(w for w in result.warnings if w.startswith("quality-mode"))
        assert ("chroma 4:2:0" in note) == (sampling == 2)

class TestOnlyIfSmaller:

    def test_output_discarded_when_not_smaller(self, rgb_image, tmp_workdir):
        """Converting BMP -> PNG with only_if_smaller_pct=99.9 should keep the
        output only if it's at least 99.9 % smaller. For our tiny synthetic
        image the PNG is still larger than the tiny threshold, so the
        output will be discarded (skipped=True)."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        # Make a very aggressive threshold: require 99.9 % reduction.
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", only_if_smaller_pct=99.9)
        assert result.skipped, "Expected skipped=True when output isn't 99.9 % smaller"
        assert result.dst is None
        assert any("only-if-smaller" in w for w in result.warnings)

    def test_output_kept_when_smaller(self, rgb_image, tmp_workdir):
        """With a generous threshold of 0.1 %, any valid conversion should keep."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", jpeg_quality=50, only_if_smaller_pct=0.1)
        assert result.success
        assert result.dst is not None
        assert result.dst.exists()

    def test_in_place_only_if_smaller_preserves_source(self, rgb_image, tmp_workdir):
        """P0 regression: in-place + only-if-smaller must NOT delete the source
        when the output doesn't meet the size threshold."""
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=95)
        original_size = src.stat().st_size
        result = convert_file(
            src, tmp_workdir, fmt="jpeg", jpeg_quality=95,
            in_place=True, only_if_smaller_pct=99.9,
            convert_to_srgb=True,  # force re-encode (bypass same-format skip)
        )
        assert result.skipped, "Expected skipped=True when output isn't smaller"
        assert src.exists(), "P0 data loss: source was deleted"
        assert src.stat().st_size == original_size, "Source was modified"


# ── 8. DPI override ──────────────────────────────────────────────────────────


class TestDPIOverride:

    def test_dpi_in_jpeg(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", dpi=(300, 300))
        assert result.success
        with Image.open(result.dst) as img:
            info_dpi = img.info.get("dpi")
            assert info_dpi is not None
            assert abs(info_dpi[0] - 300) < 1
            assert abs(info_dpi[1] - 300) < 1

    def test_dpi_in_tiff(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="tiff", dpi=(600, 600))
        assert result.success
        with Image.open(result.dst) as img:
            info_dpi = img.info.get("dpi")
            assert info_dpi is not None
            assert abs(info_dpi[0] - 600) < 1


# ── 9. ICC override ──────────────────────────────────────────────────────────


class TestICCOverride:

    def test_srgb_icc_override_embeds_profile(self, rgb_image, tmp_workdir):
        """icc_override='sRGB' should embed an ICC profile in the output."""
        # First save a source with a known ICC profile so the conversion
        # path has something to transform from.
        from PIL import ImageCms
        srgb_profile = ImageCms.createProfile("sRGB")
        icc_bytes = ImageCms.ImageCmsProfile(srgb_profile).tobytes()
        src = tmp_workdir / "src.tiff"
        rgb_image.save(src, icc_profile=icc_bytes)

        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", icc_override="sRGB")
        assert result.success
        with Image.open(result.dst) as img:
            assert img.info.get("icc_profile"), "ICC profile should be embedded"
        assert any("icc-override" in w for w in result.warnings)

    def test_srgb_override_without_source_icc(self, rgb_image, tmp_workdir):
        """If source has no ICC, override may still succeed (just embed
        the target profile without colour-space transform)."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="png", icc_override="sRGB")
        # Should succeed regardless — either transform worked or gracefully warned.
        assert result.success


# ── 10. Recompress JPEG (lossless) ────────────────────────────────────────────


class TestRecompressJPEG:

    @pytest.mark.skipif(not HAS_JPEG_RECOMPRESS,
                        reason="jpegoptim / jpegtran not on PATH")
    def test_recompress_lossless_jpeg(self, rgb_image, tmp_workdir):
        """JPEG -> JPEG with recompress_lossless should use jpegoptim/jpegtran."""
        src = tmp_workdir / "src.jpg"
        rgb_image.save(src, "JPEG", quality=95)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            recompress_lossless=True,
            convert_to_srgb=True,  # force non-no-op
        )
        assert result.success or result.skipped

    @pytest.mark.skipif(HAS_JPEG_RECOMPRESS,
                        reason="jpegoptim / jpegtran IS available")
    def test_recompress_skipped_when_no_tool(self, rgb_image, tmp_workdir):
        """Without jpegoptim/jpegtran, recompress path can't run; the file
        goes through the normal decode-reencode pipeline instead."""
        src = tmp_workdir / "src.jpg"
        rgb_image.save(src, "JPEG", quality=95)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            recompress_lossless=True,
            convert_to_srgb=True,
        )
        # Falls through to normal conversion, which should still succeed.
        assert result.success

    def test_recompress_failure_does_not_publish_copy(self, rgb_image, tmp_workdir, monkeypatch):
        """A failed optimizer must not leave a raw copy at the final path."""
        import imgconverter

        src = tmp_workdir / "src.jpg"
        dst = tmp_workdir / "out.jpg"
        rgb_image.save(src, "JPEG", quality=95)
        monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", "jpegoptim")
        monkeypatch.setattr(imgconverter, "JPEGTRAN_PATH", None)
        monkeypatch.setattr(
            imgconverter.subprocess,
            "run",
            lambda *args, **kwargs: types.SimpleNamespace(
                returncode=1, stderr="optimizer failed"
            ),
        )

        ok, message = _recompress_jpeg_lossless(src, dst, strip_metadata=False)

        assert not ok
        assert "optimizer failed" in message
        assert not dst.exists()
        assert not list(tmp_workdir.glob(".*.jpegtran.tmp"))


# ── 11. BigTIFF auto-detect ───────────────────────────────────────────────────


class TestBigTIFF:

    def test_bigtiff_warning_for_huge_estimate(self, tmp_workdir, monkeypatch):
        """When the raw-pixel estimate exceeds 4 GB, save_kwargs should get
        big_tiff=True and the warning should appear.

        We simulate this by forcing the BigTIFF decision helper to return true."""
        from PIL import Image as PILImage

        # Create small image
        src = tmp_workdir / "big.bmp"
        img = PILImage.new("RGB", (10, 10), (100, 100, 100))
        img.save(src)

        out = tmp_workdir / "out"
        monkeypatch.setattr("imgconverter._requires_bigtiff", lambda img: True)

        # Also patch img.save to avoid writing a 4.5 GB file; just write a
        # valid small TIFF and verify the kwargs were propagated.
        saved_kwargs = {}
        original_save = PILImage.Image.save

        def spy_save(self, fp, format=None, **kwargs):
            saved_kwargs.update(kwargs)
            # Write a tiny valid file instead.
            tiny = PILImage.new("RGB", (10, 10), (0, 0, 0))
            return original_save(tiny, fp, format, **kwargs)

        monkeypatch.setattr(PILImage.Image, "save", spy_save)

        result = convert_file(src, out, fmt="tiff")
        # The spy should have received big_tiff=True.
        assert result.success
        assert saved_kwargs.get("big_tiff") is True
        assert any("BigTIFF" in w for w in result.warnings)


# ── 12. Multi-frame handling ──────────────────────────────────────────────────


class TestMultiFrame:

    def test_count_frames_single(self, rgb_image, tmp_workdir):
        """A normal single-frame JPEG returns 1."""
        src = tmp_workdir / "single.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        assert count_frames(src) == 1

    def test_count_frames_multipage_tiff(self, rgb_image, tmp_workdir):
        """A multi-page TIFF should report the correct frame count."""
        src = tmp_workdir / "multi.tiff"
        frame2 = Image.new("RGB", rgb_image.size, (255, 0, 0))
        rgb_image.save(src, save_all=True, append_images=[frame2])
        assert count_frames(src) == 2


# ── 13. Scan exclude patterns ────────────────────────────────────────────────


class TestScanExclude:

    def test_exclude_pattern_skips_matching_files(self, tmp_workdir):
        """Files matching exclude patterns must not appear in scan results."""
        scan_root = tmp_workdir / "photos"
        scan_root.mkdir()

        # Create files: one normal, one matching the exclude.
        keep = scan_root / "keep.jpg"
        skip = scan_root / "keep.thumb.jpg"
        keep.write_bytes(b"\xff\xd8\xff\xe0")  # minimal JPEG SOI
        skip.write_bytes(b"\xff\xd8\xff\xe0")

        result = scan_directory(scan_root, recursive=False,
                                exclude_patterns=["*.thumb.*"])
        names = {f.name for f in result.files}
        assert "keep.jpg" in names
        assert "keep.thumb.jpg" not in names

    def test_exclude_subdirectory_glob(self, tmp_workdir):
        """An exclude glob with ** should skip files deep in the tree."""
        scan_root = tmp_workdir / "photos"
        sub = scan_root / "cache" / "thumbs"
        sub.mkdir(parents=True)

        normal = scan_root / "photo.jpg"
        cached = sub / "thumb.jpg"
        normal.write_bytes(b"\xff\xd8\xff\xe0")
        cached.write_bytes(b"\xff\xd8\xff\xe0")

        result = scan_directory(scan_root, recursive=True,
                                exclude_patterns=["cache/**"])
        names = {f.name for f in result.files}
        assert "photo.jpg" in names
        assert "thumb.jpg" not in names

    def test_exclude_output_root_from_recursive_scan(self, tmp_workdir):
        scan_root = tmp_workdir / "photos"
        output_root = scan_root / "converted"
        output_root.mkdir(parents=True)
        (scan_root / "photo.jpg").write_bytes(b"source")
        (output_root / "prior.jpg").write_bytes(b"output")

        result = scan_directory(scan_root, recursive=True, exclude_roots=[output_root])

        assert result.files == [scan_root / "photo.jpg"]

    def test_cli_scan_excludes_output_root_from_inputs(self, tmp_workdir):
        import imgconverter

        scan_root = tmp_workdir / "photos"
        output_root = scan_root / "converted"
        output_root.mkdir(parents=True)
        (scan_root / "photo.jpg").write_bytes(b"source")
        (output_root / "prior.jpg").write_bytes(b"output")
        args = _build_parser().parse_args([
            "--input", str(scan_root), "--output", str(output_root),
        ])
        base_dir, input_dirs, input_files = imgconverter._collect_cli_input_refs(args)

        result = imgconverter._scan_cli_inputs(
            args, base_dir, input_dirs, input_files, None, output_root,
        )

        assert result.files == [scan_root / "photo.jpg"]

    def test_size_or_zero_handles_vanished_scan_paths(self, tmp_workdir):
        assert _size_or_zero(tmp_workdir / "vanished.jpg") == 0

    def test_common_parent_falls_back_for_multi_root_selection(self, tmp_workdir, monkeypatch):
        import imgconverter

        first = tmp_workdir / "first" / "one.jpg"
        second = tmp_workdir / "second" / "two.jpg"
        monkeypatch.setattr(
            imgconverter.os.path,
            "commonpath",
            lambda _paths: (_ for _ in ()).throw(ValueError("different roots")),
        )

        assert _common_parent_for_paths([first.parent, second.parent]) == first.parent.resolve()

    def test_stdin_files_preserves_utf8_and_filename_whitespace(self, tmp_workdir, monkeypatch):
        import io
        import imgconverter

        first = tmp_workdir / "  Café photo .jpg"
        second = tmp_workdir / "second image.png"
        first.write_bytes(b"source")
        second.write_bytes(b"source")
        payload = f"{first}\r\n{second}\n".encode("utf-8")

        class BinaryStdin:
            buffer = io.BytesIO(payload)

        monkeypatch.setattr(sys, "stdin", BinaryStdin())
        args = _build_parser().parse_args(["--stdin-files"])

        _base, _dirs, files = imgconverter._collect_cli_input_refs(args)

        assert files == [first.resolve(), second.resolve()]

    def test_stdin_null_does_not_strip_path_bytes(self, tmp_workdir, monkeypatch):
        import io
        import imgconverter

        first = tmp_workdir / " leading.png"
        second = tmp_workdir / "trailing .png"
        first.write_bytes(b"source")
        second.write_bytes(b"source")
        payload = f"{first}\0{second}\0".encode("utf-8")

        class BinaryStdin:
            buffer = io.BytesIO(payload)

        monkeypatch.setattr(sys, "stdin", BinaryStdin())
        args = _build_parser().parse_args(["--stdin-files", "--stdin-null"])

        _base, _dirs, files = imgconverter._collect_cli_input_refs(args)

        assert files == [first.resolve(), second.resolve()]

    def test_metadata_marker_probe_is_cached_in_open_metadata(self, tmp_workdir, monkeypatch):
        import imgconverter

        source = tmp_workdir / "source.jpg"
        Image.new("RGB", (4, 4), (10, 20, 30)).save(source)
        probes = []

        def fake_marker(path, marker):
            probes.append((path, marker))
            return False

        monkeypatch.setattr(imgconverter, "_file_contains_marker", fake_marker)
        image, meta = imgconverter._open_image(source)
        try:
            presence = imgconverter._metadata_presence_from_image(image, meta, source)
        finally:
            image.close()

        assert probes == [(source, b"c2pa")]
        assert meta["c2pa"] is False
        assert presence["c2pa"] is False

    def test_scan_directory_honors_cancellation(self, tmp_workdir):
        import imgconverter

        scan_root = tmp_workdir / "photos"
        scan_root.mkdir()
        (scan_root / "photo.jpg").write_bytes(b"source")
        result = scan_directory(scan_root, cancel_check=lambda: True)

        assert result.files == []
        worker = imgconverter.ScanWorker(scan_root, True)
        worker.stop()
        assert worker._stop_event.is_set()

    def test_scan_worker_log_uses_clean_non_recursive_grammar(self, tmp_workdir):
        import imgconverter

        logs = []
        worker = imgconverter.ScanWorker(tmp_workdir, False)
        worker.log.connect(logs.append)
        worker.run()

        assert logs[0] == f"Scanning: {tmp_workdir}"

    def test_max_file_size_skips_large_inputs(self, tmp_workdir):
        scan_root = tmp_workdir / "photos"
        scan_root.mkdir()
        small = scan_root / "small.jpg"
        large = scan_root / "large.jpg"
        small.write_bytes(b"x" * 12)
        large.write_bytes(b"x" * 128)

        result = scan_directory(scan_root, recursive=False, max_file_size=64)
        names = {f.name for f in result.files}

        assert "small.jpg" in names
        assert "large.jpg" not in names


# ── 14. In-place mode ───────────────────────────────────────────────────────


class TestInPlace:

    def test_in_place_deletes_source_and_creates_output(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.bmp"
        rgb_image.save(src)
        result = convert_file(src, tmp_workdir, fmt="jpeg", in_place=True)
        assert result.success
        assert result.src_deleted
        assert not src.exists()
        assert result.dst is not None
        assert result.dst.exists()
        assert result.dst.suffix == ".jpg"

    def test_in_place_failure_preserves_source(self, tmp_workdir):
        src = tmp_workdir / "bad.bmp"
        src.write_bytes(b"not an image")
        result = convert_file(src, tmp_workdir, fmt="jpeg", in_place=True)
        assert not result.success
        assert src.exists()

    def test_in_place_same_ext_no_self_delete(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        result = convert_file(
            src, tmp_workdir, fmt="jpeg", in_place=True,
            convert_to_srgb=True,
        )
        assert result.success
        assert not result.src_deleted
        assert result.dst == src
        assert src.exists()
        assert result.dst.exists()

    def test_in_place_same_ext_skip_existing_does_not_skip_source(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        result = convert_file(
            src, tmp_workdir, fmt="jpeg", in_place=True,
            preserve_metadata=False,
            skip_existing=True,
        )
        assert result.success
        assert not result.skipped
        assert result.dst == src
        assert src.exists()

    def test_in_place_same_ext_save_failure_preserves_source(self, rgb_image, tmp_workdir, monkeypatch):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)

        def fail_save(*_args, **_kwargs):
            raise OSError("simulated disk-full failure")

        monkeypatch.setattr(Image.Image, "save", fail_save)
        result = convert_file(
            src, tmp_workdir, fmt="jpeg", in_place=True,
            preserve_metadata=False,
        )

        assert not result.success
        assert src.exists()


# ── 14b. Error code propagation ─────────────────────────────────────────────


class TestErrorCode:

    def test_error_code_set_on_oserror(self, tmp_workdir, monkeypatch):
        import errno
        src = tmp_workdir / "photo.bmp"
        src.write_bytes(b"not an image")
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg")
        assert not result.success
        assert result.error_code is None or isinstance(result.error_code, int)

    def test_error_code_none_on_non_os_error(self, tmp_workdir):
        src = tmp_workdir / "corrupt.bmp"
        src.write_bytes(b"garbage data")
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg")
        assert not result.success
        assert result.error_code is None

    def test_convert_result_has_error_code_field(self):
        r = ConvertResult(src=Path("dummy.jpg"))
        assert r.error_code is None


# ── 15. Same-format skip guard completeness ─────────────────────────────────


class TestSkipGuard:

    def test_same_format_with_watermark_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", watermark="Test|center|0.5")
        assert not result.skipped

    def test_same_format_with_canvas_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", canvas=(400, 400))
        assert not result.skipped

    def test_same_format_with_dpi_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", dpi=(300, 300))
        assert not result.skipped

    def test_same_format_with_strip_fields_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        out = tmp_workdir / "out"
        result = convert_file(
            src, out, fmt="jpeg",
            strip_fields=frozenset({"gps"}),
            convert_to_srgb=True,
        )
        assert not result.skipped

    def test_same_format_with_edit_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        result = convert_file(
            src, tmp_workdir / "out", fmt="jpeg", brightness=20,
        )
        assert result.success
        assert not result.skipped

    def test_same_format_with_png_lossy_not_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.png"
        rgb_image.save(src, "PNG")
        result = convert_file(
            src, tmp_workdir / "out", fmt="png", png_lossy=True,
        )
        assert result.success
        assert not result.skipped

    def test_same_format_no_processing_is_skipped(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "photo.jpg"
        rgb_image.save(src, "JPEG", quality=90)
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg")
        assert result.skipped


# ── 16. Strip metadata ─────────────────────────────────────────────────────


class TestStripMetadata:

    def test_strip_removes_exif(self, tmp_workdir):
        from PIL import Image
        img = Image.new("RGB", (100, 100), (128, 128, 128))
        from PIL.ExifTags import IFD
        exif = img.getexif()
        exif[0x010F] = "TestCamera"
        src = tmp_workdir / "exif.jpg"
        img.save(src, "JPEG", exif=exif.tobytes())
        with Image.open(src) as check:
            assert check.getexif().get(0x010F) == "TestCamera"
        out = tmp_workdir / "out"
        result = convert_file(src, out, fmt="jpeg", preserve_metadata=False,
                              use_exiftool=False)
        assert result.success
        with Image.open(result.dst) as opened:
            raw_exif = opened.info.get("exif", b"")
            assert not raw_exif or opened.getexif().get(0x010F) is None


# ── 17. Canvas alpha preservation ──────────────────────────────────────────


class TestCanvasAlpha:

    def test_rgba_canvas_preserves_transparency(self, rgba_image, tmp_workdir):
        canvas_img = _apply_canvas(rgba_image, (200, 200), (0, 0, 0, 0))
        assert canvas_img.mode == "RGBA"
        corner = canvas_img.getpixel((0, 0))
        assert corner[3] == 0

    def test_rgb_canvas_no_alpha_issue(self, rgb_image, tmp_workdir):
        canvas_img = _apply_canvas(rgb_image, (400, 300), (0, 0, 0))
        assert canvas_img.mode == "RGB"


class TestEditInputModes:

    def test_palette_trns_preserves_alpha_during_edit(self, tmp_workdir):
        palette = Image.new("P", (2, 1))
        palette.putpalette([255, 0, 0, 0, 255, 0] + [0] * (256 * 3 - 6))
        palette.putdata([0, 1])
        palette.info["transparency"] = 0
        assert has_transparency(palette)

        rgb, alpha = _split_alpha(palette)

        assert alpha is not None
        assert alpha.getpixel((0, 0)) == 0
        assert alpha.getpixel((1, 0)) == 255
        assert rgb.getpixel((0, 0)) == (255, 0, 0)

        src = tmp_workdir / "palette.png"
        palette.save(src, "PNG", transparency=0)
        result = convert_file(
            src, tmp_workdir / "out", fmt="auto", brightness=5,
        )
        assert result.success
        assert result.dst.suffix.lower() == ".png"
        with Image.open(result.dst) as output:
            assert output.mode == "RGBA"
            assert output.getchannel("A").getpixel((0, 0)) == 0

    def test_16_bit_edit_scales_before_rgb_conversion(self, tmp_workdir):
        source = Image.new("I;16", (2, 1))
        source.putdata([40000, 1000])
        rgb, alpha = _split_alpha(source)

        assert alpha is None
        assert rgb.getpixel((0, 0)) == (156, 156, 156)
        assert rgb.getpixel((1, 0)) == (3, 3, 3)

        src = tmp_workdir / "sixteen-bit.tiff"
        source.save(src, "TIFF")
        result = convert_file(
            src, tmp_workdir / "out", fmt="png", contrast=10,
        )
        assert result.success
        with Image.open(result.dst) as output:
            assert output.getpixel((0, 0))[0] < 240


class TestThumbnailLoader:

    def test_emits_detached_qimage_with_tight_stride(self, tmp_workdir):
        from PyQt6.QtGui import QImage

        src = tmp_workdir / "thumbnail.png"
        source = Image.new("RGB", (47, 13))
        source.putdata([
            (row, row + 1, row + 2)
            for row in range(13)
            for _column in range(47)
        ])
        source.save(src, "PNG")
        loader = _ThumbnailLoader([src], size=48)
        events = []
        loader.thumbnail_ready.connect(lambda path, image: events.append((path, image)))

        # Calling run directly keeps this regression test deterministic while
        # exercising the same worker conversion code used by QThread.start().
        loader.run()

        assert len(events) == 1
        path, image = events[0]
        assert path == str(src)
        assert isinstance(image, QImage)
        assert image.bytesPerLine() >= 47 * 3
        assert image.pixelColor(0, 0).getRgb()[:3] == (0, 1, 2)
        assert image.pixelColor(0, 12).getRgb()[:3] == (12, 13, 14)

    def test_rgba_stride_is_explicit(self, tmp_workdir):
        from PyQt6.QtGui import QImage

        src = tmp_workdir / "thumbnail-alpha.png"
        Image.new("RGBA", (47, 13), (20, 40, 60, 127)).save(src, "PNG")
        loader = _ThumbnailLoader([src], size=48)
        events = []
        loader.thumbnail_ready.connect(lambda path, image: events.append((path, image)))
        loader.run()

        assert len(events) == 1
        assert isinstance(events[0][1], QImage)
        assert events[0][1].bytesPerLine() == 47 * 4


class TestDedupScan:

    def test_missing_imagehash_is_reported_as_unavailable(self, monkeypatch):
        import imgconverter

        monkeypatch.setitem(sys.modules, "imagehash", None)
        with pytest.raises(imgconverter.DedupUnavailableError, match="pip install imagehash"):
            imgconverter._dedup_scan([])

    def test_scan_honors_cancellation_and_reports_progress(self, tmp_workdir):
        pytest.importorskip("imagehash")
        files = []
        for index in range(3):
            path = tmp_workdir / f"image-{index}.png"
            Image.new("RGB", (32, 24), (index * 20, 40, 60)).save(path, "PNG")
            files.append(path)

        progress = []
        cancelled = False

        def on_progress(current, total):
            nonlocal cancelled
            progress.append((current, total))
            cancelled = True

        assert _dedup_scan(
            files,
            cancel_check=lambda: cancelled,
            progress=on_progress,
        ) == []
        assert progress


# ── 18. Queue persistence ──────────────────────────────────────────────────


class TestWatchProfilePersistence:

    def test_load_watch_profiles_sanitizes_malformed_entries(self, tmp_workdir, monkeypatch):
        path = tmp_workdir / "watch-profiles.json"
        path.write_text(json.dumps([
            "bad",
            {"output": "missing-source"},
            {"source": str(tmp_workdir / "in"), "enabled": "false", "unknown": "drop"},
            {
                "source": str(tmp_workdir / "src"),
                "output": str(tmp_workdir / "dst"),
                "preset": "Archive Quality",
                "enabled": True,
                "last_run": "2026-06-19T00:00:00Z",
                "last_error": 404,
            },
        ]), encoding="utf-8")
        monkeypatch.setattr("imgconverter.WATCH_PROFILES_FILE", path)

        profiles = _load_watch_profiles()

        assert len(profiles) == 2
        assert profiles[0]["enabled"] is False
        assert profiles[0]["output"].endswith("converted")
        assert profiles[1]["preset"] == "Archive Quality"
        assert profiles[1]["last_error"] is None

    def test_save_watch_profiles_writes_loadable_shape(self, tmp_workdir, monkeypatch):
        path = tmp_workdir / "watch-profiles.json"
        monkeypatch.setattr("imgconverter.WATCH_PROFILES_FILE", path)

        _save_watch_profiles([
            {
                "source": str(tmp_workdir / "src"),
                "enabled": "yes",
                "last_count": "7",
                "extra": "drop",
            },
            {"source": ""},
        ])

        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["schema_version"] == 1
        assert len(saved["profiles"]) == 1
        assert saved["profiles"][0]["enabled"] is True
        assert saved["profiles"][0]["last_count"] == 7
        assert sorted(saved["profiles"][0]) == [
            "enabled", "last_count", "last_error", "last_run", "output", "preset", "source",
        ]

    def test_watch_folder_dialog_is_explicitly_on_demand(self, tmp_workdir, monkeypatch):
        import imgconverter

        path = tmp_workdir / "watch-profiles.json"
        path.write_text(json.dumps([{
            "source": str(tmp_workdir / "src"),
            "output": str(tmp_workdir / "dst"),
            "preset": "Archive Quality",
            "enabled": False,
        }]), encoding="utf-8")
        monkeypatch.setattr("imgconverter.WATCH_PROFILES_FILE", path)

        dialog = imgconverter.WatchFolderDialog()
        try:
            assert not hasattr(dialog, "toggle_btn")
            assert dialog.table.horizontalHeaderItem(3).text() == "Mode"
            assert dialog.table.item(0, 3).text() == "On demand"
            assert "on-demand" in dialog.table.accessibleDescription()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_watch_profile_add_requires_distinct_output_and_rejects_duplicates(
        self, tmp_workdir, monkeypatch
    ):
        import imgconverter

        source = tmp_workdir / "source"
        output = tmp_workdir / "output"
        source.mkdir()
        output.mkdir()
        config = tmp_workdir / "watch-profiles.json"
        monkeypatch.setattr(imgconverter, "WATCH_PROFILES_FILE", config)
        monkeypatch.setattr(
            imgconverter.QInputDialog,
            "getItem",
            lambda *_args, **_kwargs: ("Web Optimized", True),
        )

        selections = iter([str(source), str(source / "nested"), str(source), str(output)])
        monkeypatch.setattr(
            imgconverter.QFileDialog,
            "getExistingDirectory",
            lambda *_args, **_kwargs: next(selections),
        )
        dialog = imgconverter.WatchFolderDialog()
        try:
            dialog._add_profile()
            assert dialog._profiles == []
            assert "outside the source" in dialog.status_label.text()

            dialog._add_profile()
            assert len(dialog._profiles) == 1

            selections = iter([str(source), str(output)])
            dialog._add_profile()
            assert len(dialog._profiles) == 1
            assert "already exists" in dialog.status_label.text()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_watch_profile_add_cancelled_output_does_not_create_default(
        self, tmp_workdir, monkeypatch
    ):
        import imgconverter

        source = tmp_workdir / "source"
        source.mkdir()
        config = tmp_workdir / "watch-profiles.json"
        monkeypatch.setattr(imgconverter, "WATCH_PROFILES_FILE", config)
        selections = iter([str(source), ""])
        monkeypatch.setattr(
            imgconverter.QFileDialog,
            "getExistingDirectory",
            lambda *_args, **_kwargs: next(selections),
        )

        dialog = imgconverter.WatchFolderDialog()
        try:
            dialog._add_profile()
            assert dialog._profiles == []
            assert "Choose an output folder" in dialog.status_label.text()
            assert not config.exists()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_watch_profile_run_reports_deleted_preset(self, tmp_workdir, monkeypatch):
        import imgconverter

        source = tmp_workdir / "source"
        output = tmp_workdir / "output"
        source.mkdir()
        output.mkdir()
        config = tmp_workdir / "watch-profiles.json"
        config.write_text(json.dumps([{
            "source": str(source),
            "output": str(output),
            "preset": "Deleted preset",
        }]), encoding="utf-8")
        monkeypatch.setattr(imgconverter, "WATCH_PROFILES_FILE", config)

        dialog = imgconverter.WatchFolderDialog()
        try:
            dialog.table.selectRow(0)
            dialog._run_now()
            assert not dialog._run_active
            assert "no longer available" in dialog.status_label.text()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_duplicate_review_uses_one_skip_label_after_toggles(self, tmp_workdir):
        import imgconverter
        from PyQt6.QtCore import Qt

        larger = tmp_workdir / "larger.png"
        smaller = tmp_workdir / "smaller.png"
        larger.write_bytes(b"x" * 20)
        smaller.write_bytes(b"x" * 10)
        dialog = imgconverter.DuplicateReviewDialog([[smaller, larger]])
        try:
            item = dialog.table.item(1, 3)
            assert item.text() == "Skip this file"

            item.setCheckState(Qt.CheckState.Unchecked)
            assert item.text() == "Keep"
            item.setCheckState(Qt.CheckState.Checked)
            assert item.text() == "Skip this file"
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_plugin_trust_table_exposes_full_sha256_on_hover(self, monkeypatch, qtbot):
        import imgconverter

        digest = "a" * 64
        monkeypatch.setattr(imgconverter, "get_plugin_trust_rows", lambda: [{
            "name": "demo.py",
            "path": "C:/plugins/demo.py",
            "trust_ref": "demo.py",
            "status": "untrusted",
            "hash_prefix": digest[:12],
            "sha256": digest,
            "reason": "review required",
            "api_version": 1,
            "capability_schema": 1,
            "capabilities": {
                "decoders": [], "encoders": [], "storage": ["s3"], "network": True,
            },
        }])
        dialog = imgconverter.PluginTrustDialog()
        try:
            qtbot.waitUntil(lambda: dialog.table.rowCount() == 1, timeout=3000)
            assert dialog.table.horizontalHeaderItem(3).text() == "Hash (first 12)"
            assert dialog.table.item(0, 3).text() == digest[:12]
            assert dialog.table.item(0, 3).toolTip() == digest
            assert dialog.table.horizontalHeaderItem(5).text() == "Contract"
            assert "storage=s3" in dialog.table.item(0, 5).text()
            assert "network=on" in dialog.table.item(0, 5).text()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_review_summaries_use_singular_agreement(self, monkeypatch, qtbot):
        import imgconverter

        monkeypatch.setattr(imgconverter, "get_plugin_trust_rows", lambda: [{
            "name": "demo.py",
            "path": "C:/plugins/demo.py",
            "trust_ref": "demo.py",
            "status": "untrusted",
            "hash_prefix": "a" * 12,
            "sha256": "a" * 64,
            "reason": "review required",
        }])
        plugin_dialog = imgconverter.PluginTrustDialog()
        try:
            qtbot.waitUntil(lambda: plugin_dialog.table.rowCount() == 1, timeout=3000)
            assert plugin_dialog.status_label.text() == "1 plugin entry found; 1 needs review."
        finally:
            plugin_dialog.close()
            plugin_dialog.deleteLater()

        monkeypatch.setattr(imgconverter, "_load_batch_history", lambda: [{
            "timestamp": "2026-08-03T00:00:00Z",
            "surface": "gui",
            "preset": "Manual",
            "counts": {"failed": 1},
            "bytes": {},
            "options": {},
            "artifacts": {},
        }])
        history_dialog = imgconverter.BatchHistoryDialog()
        try:
            assert history_dialog.status_label.text() == "1 completed batch; 1 needs review."
        finally:
            history_dialog.close()
            history_dialog.deleteLater()

    def test_plugin_trust_inventory_hashes_off_gui_thread(self, monkeypatch, qtbot):
        import threading
        import imgconverter

        worker_thread_ids = []

        def fake_rows():
            worker_thread_ids.append(threading.get_ident())
            return [{
                "name": "demo.py",
                "path": "C:/plugins/demo.py",
                "trust_ref": "demo.py",
                "status": "trusted",
                "hash_prefix": "b" * 12,
                "sha256": "b" * 64,
                "reason": "trusted file matches manifest",
            }]

        monkeypatch.setattr(imgconverter, "get_plugin_trust_rows", fake_rows)
        dialog = imgconverter.PluginTrustDialog()
        try:
            qtbot.waitUntil(lambda: dialog.table.rowCount() == 1, timeout=3000)
            assert worker_thread_ids
            assert worker_thread_ids[0] != threading.get_ident()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_modal_dialog_helper_deletes_after_exec(self):
        import imgconverter

        class FakeDialog:
            def __init__(self):
                self.deleted = False

            def exec(self):
                return 7

            def deleteLater(self):
                self.deleted = True

        dialog = FakeDialog()
        assert imgconverter._exec_dialog_and_delete(dialog) == 7
        assert dialog.deleted


class TestQueuePersistence:

    def test_batch_journal_records_atomic_state_without_raw_paths(self, tmp_workdir, monkeypatch):
        import imgconverter

        input_dir = tmp_workdir / "input"
        output_dir = tmp_workdir / "output"
        input_dir.mkdir()
        source = input_dir / "source.bin"
        source.write_bytes(b"source-payload")
        output_dir.mkdir()
        output = output_dir / "source.png"
        monkeypatch.setattr(imgconverter, "BATCH_JOURNAL_PATH", tmp_workdir / "batch-journal.json")

        args = types.SimpleNamespace(in_place=False)
        journal = imgconverter._start_batch_journal(
            input_dir, output_dir, args, "recipe-1", [source],
        )
        journal_path = imgconverter._batch_journal_path(journal["batch_id"])
        opts = ConvertOptions(
            fmt="png",
            journal_batch_id=journal["batch_id"],
            journal_output_root=output_dir,
        )
        result = ConvertResult(src=source, size_before=source.stat().st_size)
        imgconverter._journal_transition(opts, source, "converting", result=result)
        imgconverter._journal_transition(opts, source, "prepared", output=output, result=result)
        output.write_bytes(b"encoded-output")
        result.dst = output
        result.success = True
        result.size_after = output.stat().st_size
        imgconverter._journal_transition(
            opts, source, "validated", output=output, result=result,
        )
        imgconverter._journal_transition(
            opts, source, "committed", output=output, result=result,
        )

        payload = journal_path.read_text(encoding="utf-8")
        loaded = imgconverter._load_batch_journal(journal_path)
        entry = loaded["files"][imgconverter._journal_path_key(source)]
        assert str(input_dir) not in payload
        assert str(output_dir) not in payload
        assert entry["state"] == "committed"
        assert entry["output_ref"] == "source.png"
        assert entry["output_size"] == len(b"encoded-output")
        assert entry["output_sha256"]

    def test_batch_journal_resume_validates_artifact_and_retries_ambiguous_state(
        self, tmp_workdir, monkeypatch
    ):
        import imgconverter

        input_dir = tmp_workdir / "input"
        output_dir = tmp_workdir / "output"
        input_dir.mkdir()
        output_dir.mkdir()
        source = input_dir / "source.bin"
        source.write_bytes(b"source-payload")
        output = output_dir / "source.png"
        monkeypatch.setattr(imgconverter, "BATCH_JOURNAL_PATH", tmp_workdir / "batch-journal.json")
        args = types.SimpleNamespace(in_place=False)
        journal = imgconverter._start_batch_journal(
            input_dir, output_dir, args, "recipe-1", [source],
        )
        journal_path = imgconverter._batch_journal_path(journal["batch_id"])
        opts = ConvertOptions(
            fmt="png",
            journal_batch_id=journal["batch_id"],
            journal_output_root=output_dir,
        )
        output.write_bytes(b"encoded-output")
        result = ConvertResult(
            src=source, dst=output, success=True,
            size_before=source.stat().st_size, size_after=output.stat().st_size,
        )
        imgconverter._journal_transition(
            opts, source, "committed", output=output, result=result,
        )
        loaded = imgconverter._load_batch_journal(journal_path)
        pending, ambiguous = imgconverter._journal_resume_filter(
            loaded, [source], output_dir,
        )
        assert pending == []
        assert ambiguous == []

        output.write_bytes(b"tampered-output")
        pending, ambiguous = imgconverter._journal_resume_filter(
            loaded, [source], output_dir,
        )
        assert pending == [source]
        assert ambiguous == []

        imgconverter._journal_transition(opts, source, "prepared", output=output)
        loaded = imgconverter._load_batch_journal(journal_path)
        pending, ambiguous = imgconverter._journal_resume_filter(
            loaded, [source], output_dir,
        )
        assert pending == [source]
        assert ambiguous == [source]

    def test_batch_journal_rejects_corrupted_skipped_output_reference(
        self, tmp_workdir
    ):
        import imgconverter

        source = tmp_workdir / "source.bin"
        source.write_bytes(b"source-payload")
        entry = {
            "state": "skipped",
            "source": imgconverter._journal_source_identity(source),
            "output_ref": "../outside.bin",
        }
        assert not imgconverter._journal_entry_is_terminal_and_valid(
            entry, source, tmp_workdir,
        )

    def test_batch_journal_accepts_committed_in_place_source_deletion(
        self, tmp_workdir, monkeypatch
    ):
        import imgconverter

        source = tmp_workdir / "source.bin"
        source.write_bytes(b"source-payload")
        output = tmp_workdir / "source.png"
        output.write_bytes(b"encoded-output")
        monkeypatch.setattr(imgconverter, "BATCH_JOURNAL_PATH", tmp_workdir / "batch-journal.json")
        args = types.SimpleNamespace(in_place=True)
        journal = imgconverter._start_batch_journal(
            tmp_workdir, tmp_workdir, args, "recipe-1", [source],
        )
        journal_path = imgconverter._batch_journal_path(journal["batch_id"])
        opts = ConvertOptions(
            fmt="png",
            in_place=True,
            journal_batch_id=journal["batch_id"],
            journal_output_root=tmp_workdir,
        )
        imgconverter._journal_transition(opts, source, "prepared", output=output)
        source.unlink()
        result = ConvertResult(
            src=source, dst=output, success=True, src_deleted=True,
            size_before=14, size_after=output.stat().st_size,
        )
        imgconverter._journal_transition(
            opts, source, "source_deleted", output=output,
            result=result, source_delete="deleted",
        )
        loaded = imgconverter._load_batch_journal(journal_path)
        pending, ambiguous = imgconverter._journal_resume_filter(
            loaded, [source], tmp_workdir,
        )
        assert pending == []
        assert ambiguous == []

    def test_save_and_load_roundtrip(self, tmp_workdir, monkeypatch):
        monkeypatch.setattr("imgconverter.USER_CACHE_DIR", tmp_workdir)
        monkeypatch.setattr("imgconverter.QUEUE_STATE_PATH", tmp_workdir / "queue.json")
        args = types.SimpleNamespace(format="jpeg", quality=92)
        input_dir = tmp_workdir / "input"
        output_dir = tmp_workdir / "output"
        pending = [tmp_workdir / "a.jpg", tmp_workdir / "b.jpg"]
        _save_queue_state(input_dir, output_dir, args, pending, ["done.jpg"], [])
        state = _load_queue_state()
        assert state is not None
        assert state["input"] == str(input_dir)
        assert len(state["pending"]) == 2
        assert state["done"] == ["done.jpg"]

    def test_load_corrupt_returns_none(self, tmp_workdir, monkeypatch):
        qpath = tmp_workdir / "queue.json"
        qpath.write_text("{bad json!!!")
        monkeypatch.setattr("imgconverter.QUEUE_STATE_PATH", qpath)
        assert _load_queue_state() is None

    def test_load_non_object_queue_returns_none(self, tmp_workdir, monkeypatch):
        qpath = tmp_workdir / "queue.json"
        qpath.write_text("[]")
        monkeypatch.setattr("imgconverter.QUEUE_STATE_PATH", qpath)
        assert _load_queue_state() is None

    def test_load_queue_normalizes_bad_list_fields(self, tmp_workdir, monkeypatch):
        qpath = tmp_workdir / "queue.json"
        qpath.write_text(json.dumps({"input": "in", "pending": "bad", "done": None, "failed": ["x"]}))
        monkeypatch.setattr("imgconverter.QUEUE_STATE_PATH", qpath)
        state = _load_queue_state()
        assert state is not None
        assert state["pending"] == []
        assert state["done"] == []
        assert state["failed"] == ["x"]

    def test_cli_queue_marks_skipped_files_done(self, rgb_image, tmp_workdir, monkeypatch):
        good = tmp_workdir / "already.jpg"
        bad = tmp_workdir / "bad.bmp"
        rgb_image.save(good, "JPEG", quality=90)
        bad.write_bytes(b"not an image")
        queue_path = tmp_workdir / "queue.json"
        monkeypatch.setattr("imgconverter.QUEUE_STATE_PATH", queue_path)

        args = _build_parser().parse_args([
            "--input", str(tmp_workdir),
            "--output", str(tmp_workdir / "out"),
            "--format", "jpeg",
            "--no-recursive",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_PARTIAL_FAILURE
        state = json.loads(queue_path.read_text(encoding="utf-8"))
        assert str(good) in state["done"]
        assert str(bad) in state["failed"]
        assert str(good) not in state["pending"]

    def test_resume_requires_matching_recipe(self, rgb_image, tmp_workdir, monkeypatch, capsys):
        import imgconverter

        src = tmp_workdir / "src"
        src.mkdir()
        first = src / "first.bmp"
        second = src / "second.bmp"
        rgb_image.save(first)
        rgb_image.save(second)
        output = tmp_workdir / "out"
        queue_path = tmp_workdir / "queue.json"
        monkeypatch.setattr(imgconverter, "QUEUE_STATE_PATH", queue_path)
        queue_path.write_text(json.dumps({
            "version": imgconverter.APP_VERSION,
            "input": str(src.resolve()),
            "output": str(output.resolve()),
            "format": "jpeg",
            "quality": 92,
            "pending": [str(second)],
            "done": [str(first)],
            "failed": [],
        }), encoding="utf-8")

        args = _build_parser().parse_args([
            "--input", str(src), "--output", str(output),
            "--format", "png", "--resume", "--no-recursive",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_OK
        assert (output / "first.png").exists()
        assert (output / "second.png").exists()
        assert "no compatible previous queue" in capsys.readouterr().out

    def test_keyboard_interrupt_saves_queue_and_returns_cancelled(
        self, rgb_image, tmp_workdir, monkeypatch
    ):
        import concurrent.futures
        import imgconverter

        src = tmp_workdir / "src"
        src.mkdir()
        image = src / "image.bmp"
        rgb_image.save(image)
        output = tmp_workdir / "out"
        saved = {}

        class InterruptingExecutor:
            shutdown_calls = []

            def __init__(self, max_workers):
                self.max_workers = max_workers

            def submit(self, *args, **kwargs):
                raise KeyboardInterrupt

            def shutdown(self, **kwargs):
                self.shutdown_calls.append(kwargs)

        executor = InterruptingExecutor
        monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", executor)
        monkeypatch.setattr(
            imgconverter,
            "_save_queue_state",
            lambda input_dir, output_dir, args, pending, done, failed: saved.update({
                "input": input_dir,
                "output": output_dir,
                "pending": pending,
                "done": done,
                "failed": failed,
            }),
        )
        monkeypatch.setattr(imgconverter, "_append_batch_history", lambda record: (True, ""))

        args = _build_parser().parse_args([
            "--input", str(src), "--output", str(output),
            "--format", "png", "--no-recursive",
        ])
        with pytest.raises(SystemExit) as exc:
            _run_cli(args)

        assert exc.value.code == EXIT_CANCELLED
        assert saved["pending"] == [image]
        assert executor.shutdown_calls == [{"wait": False, "cancel_futures": True}]

    def test_watch_keyboard_interrupt_returns_cancelled(self, tmp_workdir, monkeypatch):
        import builtins
        import imgconverter
        import time as real_time

        source = tmp_workdir / "watch"
        source.mkdir()
        output = tmp_workdir / "out"
        args = _build_parser().parse_args([
            "--input", str(source), "--output", str(output),
            "--format", "png", "--watch", "--watch-interval", "1",
        ])

        def interrupt_sleep(_seconds):
            raise KeyboardInterrupt

        class ClockProxy:
            def __getattr__(self, name):
                return getattr(real_time, name)

            sleep = staticmethod(interrupt_sleep)

        monkeypatch.setattr(imgconverter, "time", ClockProxy())

        real_import = builtins.__import__

        def without_watchdog(name, *args, **kwargs):
            if name.startswith("watchdog"):
                raise ImportError("watchdog disabled for polling-path test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", without_watchdog)

        assert imgconverter._watch_directory(args, source, output) == EXIT_CANCELLED

    @pytest.mark.parametrize("trigger_move", [False, True])
    def test_watchdog_processes_existing_and_atomic_move_files(
        self, tmp_workdir, monkeypatch, trigger_move
    ):
        import sys as runtime_sys
        import time as real_time
        import types
        import imgconverter

        source = tmp_workdir / "watch"
        source.mkdir()
        image = source / "photo.jpg"
        image.write_bytes(b"image")
        output = tmp_workdir / "out"
        args = _build_parser().parse_args([
            "--input", str(source), "--output", str(output),
            "--format", "png", "--watch", "--watch-interval", "1",
        ])

        class FakeHandler:
            pass

        class FakeObserver:
            def schedule(self, handler, path, recursive):
                self.handler = handler

            def start(self):
                if trigger_move:
                    self.handler.on_moved(types.SimpleNamespace(
                        is_directory=False,
                        src_path=str(source / "photo.part"),
                        dest_path=str(image),
                    ))

            def stop(self):
                pass

            def join(self, timeout=None):
                pass

            def is_alive(self):
                return True

        watchdog_package = types.ModuleType("watchdog")
        watchdog_package.__path__ = []
        watchdog_observers = types.ModuleType("watchdog.observers")
        watchdog_observers.Observer = FakeObserver
        watchdog_events = types.ModuleType("watchdog.events")
        watchdog_events.FileSystemEventHandler = FakeHandler
        monkeypatch.setitem(runtime_sys.modules, "watchdog", watchdog_package)
        monkeypatch.setitem(runtime_sys.modules, "watchdog.observers", watchdog_observers)
        monkeypatch.setitem(runtime_sys.modules, "watchdog.events", watchdog_events)

        converted = []

        def fake_convert(path, output_dir, seq=1, opts=None):
            converted.append(path)
            return imgconverter.ConvertResult(
                src=path,
                dst=output_dir / "photo.png",
                success=True,
                size_before=path.stat().st_size,
                size_after=1,
            )

        monkeypatch.setattr(imgconverter, "convert_file", fake_convert)
        sleeps = 0

        def sleep_until_processed(_seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2:
                raise KeyboardInterrupt

        class ClockProxy:
            def __getattr__(self, name):
                return getattr(real_time, name)

            sleep = staticmethod(sleep_until_processed)

        monkeypatch.setattr(imgconverter, "time", ClockProxy())

        assert imgconverter._watch_directory(args, source, output) == EXIT_CANCELLED
        assert converted == [image]


# ── 19. Multi-frame export ─────────────────────────────────────────────────


class TestMultiFrameExport:

    def test_extract_frames_produces_sequence(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "multi.tiff"
        frame2 = Image.new("RGB", rgb_image.size, (255, 0, 0))
        rgb_image.save(src, save_all=True, append_images=[frame2])
        out = tmp_workdir / "out"
        result = _convert_animated_or_sequence(
            src, out, "jpeg", extract_frames=True,
        )
        assert result.success
        assert result.dst is not None
        exported = list((out).glob("*.jpg"))
        assert len(exported) == 2

    def test_extract_frames_respects_quality_option(self, tmp_workdir):
        src = tmp_workdir / "quality.tiff"
        frame1 = Image.effect_noise((160, 160), 80).convert("RGB")
        frame2 = Image.effect_noise((160, 160), 90).convert("RGB")
        frame1.save(src, save_all=True, append_images=[frame2])

        high = _convert_animated_or_sequence(
            src, tmp_workdir / "high", "jpeg", extract_frames=True,
            opts=ConvertOptions(fmt="jpeg", jpeg_quality=96),
        )
        low = _convert_animated_or_sequence(
            src, tmp_workdir / "low", "jpeg", extract_frames=True,
            opts=ConvertOptions(fmt="jpeg", jpeg_quality=50),
        )

        assert high.success and low.success
        assert high.size_after > low.size_after

    def test_extract_frames_respects_resize_option(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "resize.tiff"
        frame2 = Image.new("RGB", rgb_image.size, (255, 0, 0))
        rgb_image.save(src, save_all=True, append_images=[frame2])

        result = _convert_animated_or_sequence(
            src, tmp_workdir / "out", "png", extract_frames=True,
            opts=ConvertOptions(fmt="png", resize_mode="max_dim", resize_value=32),
        )

        assert result.success
        with Image.open(result.dst) as out_img:
            assert max(out_img.size) == 32

    def test_extract_frames_respects_metadata_option(self, tmp_workdir):
        src = tmp_workdir / "metadata.tiff"
        frame = Image.new("RGB", (48, 48), (20, 80, 120))
        exif = frame.getexif()
        exif[0x010F] = "MultiFrameMake"
        frame.save(
            src,
            save_all=True,
            append_images=[Image.new("RGB", (48, 48), (120, 80, 20))],
            exif=exif.tobytes(),
        )

        kept = _convert_animated_or_sequence(
            src, tmp_workdir / "kept", "jpeg", extract_frames=True,
            opts=ConvertOptions(fmt="jpeg", preserve_metadata=True),
        )
        stripped = _convert_animated_or_sequence(
            src, tmp_workdir / "stripped", "jpeg", extract_frames=True,
            opts=ConvertOptions(fmt="jpeg", preserve_metadata=False),
        )

        assert kept.success and stripped.success
        with Image.open(kept.dst) as kept_img:
            assert kept_img.getexif().get(0x010F) == "MultiFrameMake"
        with Image.open(stripped.dst) as stripped_img:
            assert stripped_img.getexif().get(0x010F) is None

    def test_animated_save_preserves_frame_durations_and_edit_warning_once(self, tmp_workdir, monkeypatch):
        src = tmp_workdir / "timed.gif"
        frames = [
            Image.new("RGB", (8, 8), (255, 0, 0)),
            Image.new("RGB", (8, 8), (0, 0, 255)),
        ]
        frames[0].save(
            src,
            "GIF",
            save_all=True,
            append_images=[frames[1]],
            duration=[40, 280],
            loop=0,
        )

        captured_durations = []
        original_save = Image.Image.save

        def capture_save(image, fp, *args, **kwargs):
            if str(fp).endswith(".webp"):
                captured_durations.append(kwargs.get("duration"))
            return original_save(image, fp, *args, **kwargs)

        monkeypatch.setattr(Image.Image, "save", capture_save)
        result = _convert_animated_or_sequence(
            src,
            tmp_workdir / "out",
            "webp",
            extract_frames=False,
            opts=ConvertOptions(fmt="webp", brightness=10),
        )

        assert result.success
        assert result.warnings.count("edit: applied image adjustments") == 1
        assert captured_durations == [[40, 280]]


# ── 20. Qt event-loop accessibility and keyboard tests ─────────────────────

_qt_skip_reason = None
try:
    import os as _qt_os
    _qt_os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication as _QApp
    from PyQt6.QtCore import Qt as _Qt
    _qt_app = _QApp.instance() or _QApp([])
    _HAS_QT_OFFSCREEN = True
except Exception as _qt_err:
    _HAS_QT_OFFSCREEN = False
    _qt_skip_reason = str(_qt_err)


@pytest.mark.skipif(not _HAS_QT_OFFSCREEN, reason=_qt_skip_reason or "PyQt6 offscreen unavailable")
class TestQtAccessibility:

    @pytest.fixture(autouse=True)
    def _window(self):
        import imgconverter
        self.window = imgconverter.MainWindow()
        yield
        self.window.close()

    def test_primary_controls_have_accessible_names(self):
        w = self.window
        named = []
        for attr in ("src_edit", "dst_edit", "fmt_combo", "quality_slider",
                     "workers_spin", "scan_btn", "convert_btn", "stop_btn",
                     "meta_combo", "when_done_combo"):
            widget = getattr(w, attr, None)
            if widget and widget.accessibleName():
                named.append(attr)
        assert len(named) >= 6

    def test_main_controls_use_sentence_case_microcopy(self):
        w = self.window

        assert w.paste_btn.text() == "Paste image"
        assert w.open_output_btn.text() == "Open output"
        assert w.export_log_btn.text() == "Export log"
        assert w.export_csv_btn.text() == "Export report"
        assert [w.when_done_combo.itemText(i) for i in range(4)] == [
            "Do nothing", "Close app", "Sleep", "Shutdown",
        ]
        assert [w.meta_combo.itemText(i) for i in range(4)] == [
            "Preserve all", "Strip GPS only", "Strip GPS + device info", "Strip all",
        ]
        assert [w.resize_combo.itemText(i) for i in range(2)] == ["Max dimension", "Scale"]
        assert [w.frames_combo.itemText(i) for i in range(3)] == [
            "First frame only", "Extract all frames", "Preserve animation",
        ]

    def test_workspace_navigation_exposes_five_first_class_pages(self):
        w = self.window

        assert list(w._page_widgets) == ["convert", "history", "watch", "plugins", "tools"]
        for key in w._page_widgets:
            w._select_workspace_page(key)
            assert w.page_stack.currentWidget() is w._page_widgets[key]
            assert w._nav_buttons[key].property("active") is True
            assert all(
                button.property("active") is (nav_key == key)
                for nav_key, button in w._nav_buttons.items()
            )

    def test_history_workspace_uses_redacted_live_records(self, monkeypatch):
        import imgconverter

        record = {
            "timestamp": "2026-08-08T14:14:00+00:00",
            "surface": "gui",
            "preset": "Web delivery",
            "options": {"format": "webp", "quality": 86, "workers": 8},
            "counts": {"converted": 12, "skipped": 1, "failed": 0},
            "bytes": {"before": 4096, "after": 2048},
            "timing": {"wall_seconds": 2.5},
            "artifacts": {},
            "privacy": {"source_paths_stored": False},
        }
        monkeypatch.setattr(imgconverter, "_load_batch_history", lambda: [record])

        self.window._select_workspace_page("history")

        assert self.window.history_page_table.rowCount() == 1
        assert self.window.history_page_table.item(0, 1).text() == "Desktop app"
        assert self.window.history_detail_badge.text() == "Completed"
        assert self.window.history_detail_values["format"].text() == "WEBP"
        assert "source" not in self.window.history_detail_values["artifacts"].text().lower()

    def test_plugin_workspace_surfaces_contract_and_exact_hash_actions(self):
        row = {
            "name": "S3 Storage Export",
            "path": "~/.imgconverter/plugins/s3_export.py",
            "trust_ref": "s3_export.py",
            "status": "untrusted",
            "hash_prefix": "8f3a7c9e1d2b",
            "api_version": 1,
            "capability_schema": 1,
            "capabilities": {
                "decoders": [], "encoders": [], "storage": ["s3"], "network": True,
            },
        }

        self.window._apply_plugin_page_rows([row])
        self.window.plugins_page_table.selectRow(0)

        assert self.window.plugins_page_table.item(0, 2).text() == "Needs review"
        assert self.window.plugins_detail_values["sha"].text() == "8f3a7c9e1d2b"
        assert "Network access" in self.window.plugins_detail_values["capabilities"].text()
        assert self.window.plugins_trust_btn.isEnabled()
        assert not self.window.plugins_block_btn.isEnabled()

    def test_update_check_thread_stops_before_window_close(self, monkeypatch):
        import threading
        import imgconverter

        started = threading.Event()
        release = threading.Event()

        def fake_update_check(_current_version):
            started.set()
            release.wait(2)
            return "99.0.0"

        monkeypatch.setattr(imgconverter, "_check_for_update", fake_update_check)
        self.window.settings.setValue("update_check_enabled", True)
        self.window.settings.setValue("last_update_check", 0)
        self.window._maybe_check_for_update()
        assert started.wait(1)

        threading.Timer(0.05, release.set).start()
        worker = self.window._update_worker
        self.window.close()

        assert worker is not None
        assert not worker.isRunning()

    def test_close_timeout_hides_until_conversion_thread_finishes(self, monkeypatch):
        import imgconverter

        class BusyWorker:
            def __init__(self):
                self.stop_called = False
                self.wait_timeout = None

            def isRunning(self):
                return True

            def stop(self):
                self.stop_called = True

            def wait(self, timeout):
                self.wait_timeout = timeout
                return False

        class CloseEvent:
            ignored = False

            def ignore(self):
                self.ignored = True

        worker = BusyWorker()
        event = CloseEvent()
        self.window._worker = worker
        self.window.closeEvent(event)

        assert worker.stop_called
        assert worker.wait_timeout == 10000
        assert event.ignored
        assert self.window._deferred_close
        assert self.window.isHidden()

        closed = []
        monkeypatch.setattr(self.window, "close", lambda: closed.append(True))
        self.window._on_conversion_thread_finished()
        assert closed == [True]
        assert not self.window._deferred_close

        self.window._worker = None
        self.window.show()

    def test_edit_controls_build_stacked_convert_options(self):
        w = self.window
        w.brightness_spin.setValue(10)
        w.blur_spin.setValue(1.5)
        w.grayscale_chk.setChecked(True)
        w.tint_edit.setText("#3a6ea5@25")
        w.border_width_spin.setValue(6)
        w.border_color_edit.setText("#101010")
        w.edit_preset_combo.setCurrentIndex(w.edit_preset_combo.findData("vivid"))
        w.social_combo.setCurrentIndex(w.social_combo.findData("og-image"))

        values = w._gui_edit_values()

        assert values["brightness"] == 10
        assert values["contrast"] == 15  # vivid preset stacks on explicit controls
        assert values["saturation"] == 30
        assert values["blur"] == 1.5
        assert values["grayscale"] is True
        assert values["tint"] == "#3a6ea5@25"
        assert values["border_width"] == 6
        assert values["border_color"] == "#101010"
        assert values["canvas"] == (1200, 628)

        # An explicit canvas remains the higher-priority framing choice.
        w.canvas_edit.setText("800x600")
        assert w._gui_edit_values()["canvas"] == (800, 600)
        w.canvas_edit.clear()
        w.edit_preset_combo.setCurrentIndex(0)
        w.social_combo.setCurrentIndex(0)
        w.brightness_spin.setValue(0)
        w.blur_spin.setValue(0)
        w.grayscale_chk.setChecked(False)
        w.tint_edit.clear()
        w.border_width_spin.setValue(0)
        w.border_color_edit.setText("#ffffff")

    def test_tab_order_covers_primary_flow(self):
        w = self.window
        focus_chain = []
        widget = w.src_edit
        seen = set()
        for _ in range(30):
            name = widget.objectName() or type(widget).__name__
            if id(widget) in seen:
                break
            seen.add(id(widget))
            focus_chain.append(name)
            widget = widget.nextInFocusChain()

        assert len(focus_chain) >= 8

    def test_responsive_workspace_stacks_at_compact_width(self):
        import imgconverter

        w = self.window
        w.resize(820, 700)
        w._sync_responsive_layout()
        _qt_app.processEvents()
        assert w.workspace_splitter.orientation() == _Qt.Orientation.Vertical

        w.resize(1200, 800)
        w._sync_responsive_layout()
        _qt_app.processEvents()
        assert w.workspace_splitter.orientation() == _Qt.Orientation.Horizontal

    def test_busy_restore_respects_dependent_controls(self):
        w = self.window
        w.resize_chk.setChecked(False)
        w.only_if_smaller_chk.setChecked(False)

        w._set_conversion_busy(True)
        w._set_conversion_busy(False)

        assert not w.resize_combo.isEnabled()
        assert not w.resize_spin.isEnabled()
        assert not w.only_if_smaller_spin.isEnabled()

    def test_scan_validation_keeps_summary_surface_unchanged(self, tmp_workdir):
        w = self.window
        w.src_edit.setText(str(tmp_workdir))
        original_filters = {
            name: checkbox.isChecked()
            for name, checkbox in w._format_filters.items()
        }
        original_max_size = w.max_file_size_edit.text()
        try:
            w.summary_empty.setVisible(False)
            w.stats_frame.setVisible(True)
            w.progress_bar.setVisible(True)
            w.progress_bar.setValue(42)
            for checkbox in w._format_filters.values():
                checkbox.setChecked(False)

            w._scan()

            assert w.summary_empty.isHidden()
            assert not w.stats_frame.isHidden()
            assert not w.progress_bar.isHidden()
            assert w.progress_bar.value() == 42

            for name, checked in original_filters.items():
                w._format_filters[name].setChecked(checked)
            w.max_file_size_edit.setText("not-a-size")
            w._scan()

            assert w.summary_empty.isHidden()
            assert not w.stats_frame.isHidden()
            assert not w.progress_bar.isHidden()
            assert w.progress_bar.value() == 42
        finally:
            for name, checked in original_filters.items():
                w._format_filters[name].setChecked(checked)
            w.max_file_size_edit.setText(original_max_size)

    def test_review_table_warns_for_all_auto_same_format_families(self, tmp_workdir, rgb_image):
        w = self.window
        png = tmp_workdir / "graphic.png"
        webp = tmp_workdir / "graphic.webp"
        rgb_image.save(png, "PNG")
        rgb_image.save(webp, "WEBP")
        w.fmt_combo.setCurrentIndex(0)
        w._populate_review_table([png, webp])

        warnings = [
            w._review_table.item(row, 6).text()
            for row in range(w._review_table.rowCount())
        ]
        assert warnings == ["Same-format skip likely", "Same-format skip likely"]
        if w._thumb_loader and w._thumb_loader.isRunning():
            w._thumb_loader.stop()
            assert w._thumb_loader.wait(3000)

    def test_file_progress_timer_starts_and_bar_text_is_visible(self):
        w = self.window

        assert w.progress_bar.isTextVisible()
        w._on_current_file("large-file-name.png")

        assert w._file_timer.isActive()
        assert w._file_display_name == "large-file-name.png"
        w._file_timer.stop()

    def test_open_pause_span_is_folded_once(self, monkeypatch):
        import imgconverter

        w = self.window
        monkeypatch.setattr(imgconverter.time, "perf_counter", lambda: 20.0)
        w._paused_total = 1.5
        w._pause_start = 12.0

        w._fold_open_pause_span()
        assert w._paused_total == 9.5
        assert w._pause_start == 0.0

        w._fold_open_pause_span()
        assert w._paused_total == 9.5

    def test_dialog_geometry_uses_named_settings_store(self, monkeypatch):
        import imgconverter
        from PyQt6.QtWidgets import QDialog

        calls = []

        class FakeSettings:
            def __init__(self, *args):
                calls.append(args)

            def value(self, _key):
                return None

            def setValue(self, _key, _value):
                return None

        monkeypatch.setattr(imgconverter, "QSettings", FakeSettings)
        dialog = QDialog()
        try:
            imgconverter._restore_dialog_geometry(dialog, 320, 240)
        finally:
            dialog.close()

        assert calls
        assert calls[0] == ("ImgConverter", "ImgConverter")

    def test_power_actions_are_not_persisted_between_sessions(self):
        w = self.window
        w.when_done_combo.setCurrentIndex(3)
        w._save_state()
        assert w.settings.value("when_done") == 0

        w.settings.setValue("when_done", 3)
        w.when_done_combo.setCurrentIndex(3)
        w._restore_state()

        assert w.when_done_combo.currentIndex() == 0
        assert w.settings.value("when_done") == 0

    def test_recent_dirs_normalize_case_and_reject_invalid_shapes(self):
        import imgconverter

        self.window.settings.setValue(
            "recent_dirs",
            json.dumps(["C:\\Photos", "c:\\photos", 42, None, ""]),
        )
        assert self.window._get_recent_dirs() == [os.path.normpath("C:\\Photos")]

        self.window.settings.setValue("recent_dirs", json.dumps({"path": "C:\\Photos"}))
        assert self.window._get_recent_dirs() == []

        self.window._add_recent_dir("C:\\Photos")
        self.window._add_recent_dir("c:\\photos")
        saved = json.loads(self.window.settings.value("recent_dirs"))
        assert len(saved) == 1
        assert os.path.normcase(saved[0]) == os.path.normcase(os.path.normpath("c:\\photos"))

    def test_clipboard_save_failure_is_reported(self, tmp_workdir, monkeypatch):
        import imgconverter
        from PyQt6.QtCore import QMimeData

        class FakeImage:
            def isNull(self):
                return False

            def save(self, *_args):
                return False

        class FakeClipboard:
            def image(self):
                return FakeImage()

            def mimeData(self):
                return QMimeData()

        monkeypatch.setattr(imgconverter, "USER_CACHE_DIR", tmp_workdir / "cache")
        monkeypatch.setattr(imgconverter.QApplication, "clipboard", lambda: FakeClipboard())
        states = []
        monkeypatch.setattr(
            self.window,
            "_set_workflow_state",
            lambda state, message=None, tone=None: states.append((state, message, tone)),
        )

        self.window._paste_clipboard()

        assert states[-1][0] == "Paste failed"
        assert states[-1][2] == "warning"
        assert self.window._scan_result is None

    def test_find_similar_runs_off_gui_thread_and_can_cancel(self, tmp_workdir, monkeypatch, qtbot):
        import imgconverter
        import time

        def slow_scan(files, **kwargs):
            progress = kwargs["progress"]
            cancel_check = kwargs["cancel_check"]
            for current in range(1, 100):
                time.sleep(0.005)
                if cancel_check():
                    return []
                progress(current, 100)
            return []

        monkeypatch.setattr(imgconverter, "_dedup_scan", slow_scan)
        w = self.window
        w._scan_result = imgconverter.ScanResult(
            files=[tmp_workdir / "one.jpg", tmp_workdir / "two.jpg"],
        )

        w._check_duplicates()

        assert w._dedup_worker is not None
        assert w._dedup_worker.isRunning()
        assert not w.progress_bar.isHidden()
        w._stop()
        qtbot.waitUntil(lambda: w._dedup_worker is None, timeout=3000)
        assert "cancelled" in w.log_view.toPlainText().lower()

    def test_drag_drop_is_ignored_while_worker_or_scan_is_running(self):
        w = self.window
        old_worker = w._worker
        old_scanner = getattr(w, "_scanner", None)

        class BusyEvent:
            def __init__(self):
                self.ignored = False

            def ignore(self):
                self.ignored = True

            def mimeData(self):
                raise AssertionError("busy drag/drop must not inspect or mutate payload")

        try:
            for attr in ("_worker", "_scanner"):
                w._worker = None
                if attr == "_worker":
                    w._worker = types.SimpleNamespace(isRunning=lambda: True)
                else:
                    w._scanner = types.SimpleNamespace(isRunning=lambda: True)
                for handler in (w.dragEnterEvent, w.dragMoveEvent, w.dropEvent):
                    event = BusyEvent()
                    handler(event)
                    assert event.ignored
                if attr == "_scanner":
                    delattr(w, "_scanner")
        finally:
            w._worker = old_worker
            if old_scanner is None:
                if hasattr(w, "_scanner"):
                    delattr(w, "_scanner")
            else:
                w._scanner = old_scanner

    def test_summary_mirrors_semantic_workflow_state(self):
        w = self.window
        w._set_workflow_state("Partial failure", "12 converted; 2 need review.")

        assert w.summary_headline.text() == "Partial failure"
        assert w.summary_headline.property("tone") == "warning"
        assert w.summary_detail.text() == "12 converted; 2 need review."

    def test_main_window_has_no_hidden_shortcuts(self):
        import imgconverter

        assert self.window.findChildren(imgconverter.QShortcut) == []

    def test_scan_button_is_keyboard_activatable(self):
        w = self.window
        assert w.scan_btn.isEnabled()
        assert w.scan_btn.focusPolicy() != _Qt.FocusPolicy.NoFocus

    def test_format_combo_is_keyboard_navigable(self):
        w = self.window
        assert w.fmt_combo.focusPolicy() != _Qt.FocusPolicy.NoFocus
        assert w.fmt_combo.count() >= 6

    def test_input_filters_are_progressively_disclosed(self):
        w = self.window
        assert w.filter_group.isHidden()

        w.filter_toggle.setChecked(True)
        assert not w.filter_group.isHidden()
        assert "Hide input format filters" in w.filter_toggle.text()

        w.filter_toggle.setChecked(False)
        assert w.filter_group.isHidden()
        assert "Show input format filters" in w.filter_toggle.text()

    def test_validation_style_clears_when_max_file_size_changes(self):
        w = self.window
        w.max_file_size_edit.setText("500MB")
        w._set_line_error(w.max_file_size_edit, "Use a size like 500MB")
        assert w.max_file_size_edit.property("validationState") == "error"

        w.max_file_size_edit.setText("600MB")

        assert w.max_file_size_edit.property("validationState") == ""

    def test_convert_reports_output_mkdir_failure(self, tmp_workdir, monkeypatch):
        import imgconverter

        w = self.window
        src = tmp_workdir / "source"
        dst = tmp_workdir / "output"
        w.src_edit.setText(str(src))
        w.dst_edit.setText(str(dst))
        w._scan_result = imgconverter.ScanResult(files=[tmp_workdir / "photo.bmp"])
        original_mkdir = Path.mkdir

        def fail_output_mkdir(path, *args, **kwargs):
            if path == dst:
                raise PermissionError("simulated permission failure")
            return original_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", fail_output_mkdir)
        w._convert()

        assert w.dst_edit.property("validationState") == "error"

    def test_export_log_reports_write_failure(self, tmp_workdir, monkeypatch):
        import imgconverter

        w = self.window
        monkeypatch.setattr(
            imgconverter.QFileDialog,
            "getSaveFileName",
            lambda *args, **kwargs: (str(tmp_workdir / "log.txt"), ""),
        )

        def fail_write(*args, **kwargs):
            raise OSError("permission denied")

        monkeypatch.setattr(imgconverter, "_write_text_atomic", fail_write)

        w.log_view.setPlainText("session log")
        w._export_log()

        assert w.workflow_state.text() == "Export failed"
        assert "Could not export log" in w.log_view.toPlainText()

    def test_batch_history_dialog_is_read_only(self, tmp_workdir):
        import imgconverter

        record = imgconverter._build_batch_history_record(
            surface="gui",
            results=[
                ConvertResult(
                    src=tmp_workdir / "source.bmp",
                    dst=tmp_workdir / "out" / "source.png",
                    success=True,
                    size_before=256,
                    size_after=128,
                )
            ],
            options={"format": "png", "quality": 92, "workers": 4},
            preset_name="Manual",
        )
        ok, _error = imgconverter._append_batch_history(record)
        assert ok is True

        dialog = imgconverter.BatchHistoryDialog(self.window)
        try:
            assert dialog.table.rowCount() == 1
            assert dialog.table.item(0, 1).text() == "Desktop app"
            assert dialog.table.editTriggers() == imgconverter.QTableWidget.EditTrigger.NoEditTriggers
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_batch_history_dialog_tolerates_foreign_nested_values(self, tmp_workdir, monkeypatch):
        import imgconverter

        path = tmp_workdir / "batch-history.json"
        path.write_text(json.dumps({
            "records": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "surface": "foreign-tool",
                    "preset": "Imported",
                    "options": {"format": "png", "quality": "n/a", "workers": "?"},
                    "counts": "3",
                    "bytes": {"before": "n/a", "after": None},
                },
                {
                    "timestamp": "2026-08-02T00:00:00Z",
                    "surface": "cli",
                    "counts": {"converted": "2", "failed": "2"},
                    "bytes": {"before": "4096", "after": "2048"},
                },
            ],
        }), encoding="utf-8")
        monkeypatch.setattr(imgconverter, "BATCH_HISTORY_PATH", path)

        dialog = imgconverter.BatchHistoryDialog(self.window)
        try:
            assert dialog.table.rowCount() == 2
            assert "2 converted" in dialog.table.item(0, 4).text()
            assert "4.0 KB" in dialog.table.item(0, 5).text()
            assert "0 converted" in dialog.table.item(1, 4).text()
            assert "0.0 B" in dialog.table.item(1, 5).text()
            assert "1 needs review" in dialog.status_label.text()
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_export_csv_writes_report(self, tmp_workdir, monkeypatch):
        import imgconverter

        w = self.window
        target = tmp_workdir / "report.csv"
        monkeypatch.setattr(
            imgconverter.QFileDialog,
            "getSaveFileName",
            lambda *args, **kwargs: (str(target), ""),
        )
        w._results = [
            ConvertResult(
                src=tmp_workdir / "source.bmp",
                dst=tmp_workdir / "out" / "source.png",
                success=True,
                size_before=100,
                size_after=64,
                elapsed=0.125,
                warnings=["metadata copied"],
                metadata_report={"icc_before": True, "icc_after": True},
            )
        ]

        w._export_csv()

        report = target.read_text(encoding="utf-8")
        assert "Source,Output,Status" in report
        assert "source.bmp" in report
        assert "metadata copied" in report


# ── Watch mode integration ───────────────────────────────────────────────────


class TestWatchModeIntegration:
    """Watch mode debounce and ConvertOptions forwarding without a live polling loop."""

    def test_new_file_converts_with_options(self, rgb_image, tmp_workdir):
        """Simulate the watch-mode conversion path: file appears, opts forwarded."""
        src = tmp_workdir / "watch_in"
        src.mkdir()
        out = tmp_workdir / "watch_out"
        img_path = src / "photo.bmp"
        rgb_image.save(img_path)

        opts = ConvertOptions(fmt="png", jpeg_quality=75)
        result = convert_file(img_path, out, opts=opts)
        assert result.success
        assert result.dst.suffix == ".png"

    def test_run_now_scan_excludes_profile_output(self, tmp_workdir, monkeypatch):
        import imgconverter

        source = tmp_workdir / "watch_in"
        output = source / "converted"
        source.mkdir()
        captured = {}

        def fake_scan(*_args, **kwargs):
            captured.update(kwargs)
            return imgconverter.ScanResult()

        monkeypatch.setattr(imgconverter, "scan_directory", fake_scan)
        worker = imgconverter._RunNowWorker(
            source, output, ConvertOptions(fmt="png"),
        )
        worker.run()

        assert captured["exclude_roots"] == [output]

    def test_run_now_worker_reports_cancellation(self, tmp_workdir):
        import imgconverter

        worker = imgconverter._RunNowWorker(
            tmp_workdir, tmp_workdir / "out", ConvertOptions(fmt="png"),
        )
        events = []
        worker.finished_run.connect(lambda *args: events.append(args))
        worker.stop()
        worker.run()

        assert events == [(0, 0, 0, "cancelled")]

    def test_watch_folder_close_is_nonblocking_and_records_cancelled(self, tmp_workdir, monkeypatch):
        import imgconverter
        from PyQt6.QtWidgets import QDialog

        path = tmp_workdir / "watch-profiles.json"
        path.write_text(json.dumps([{"source": str(tmp_workdir / "src")}]), encoding="utf-8")
        monkeypatch.setattr(imgconverter, "WATCH_PROFILES_FILE", path)

        class FakeSignal:
            def disconnect(self, _slot):
                pass

        class FakeWorker:
            scan_ready = FakeSignal()
            progress = FakeSignal()
            finished_run = FakeSignal()
            stop_called = False

            def stop(self):
                self.stop_called = True

        dialog = imgconverter.WatchFolderDialog()
        try:
            dialog._run_now_row = 0
            dialog._run_active = True
            worker = FakeWorker()
            dialog._run_now_worker = worker
            dialog.done(QDialog.DialogCode.Rejected)
            assert worker.stop_called
            assert dialog._profiles[0]["last_error"] == "cancelled"
            saved = json.loads(path.read_text(encoding="utf-8"))
            assert saved["schema_version"] == imgconverter.WATCH_PROFILES_SCHEMA
            assert saved["profiles"][0]["last_error"] == "cancelled"
        finally:
            dialog.close()
            dialog.deleteLater()

    def test_debounce_size_stability(self, tmp_workdir):
        """Debounce logic: file must have stable size across two polls."""
        src = tmp_workdir / "growing.bmp"
        src.write_bytes(b"\x00" * 100)

        seen_sizes: dict[Path, int] = {}
        current = []

        size = src.stat().st_size
        if seen_sizes.get(src) == size:
            current.append(src)
        else:
            seen_sizes[src] = size

        assert current == [], "First poll should defer — size not yet stable"

        size2 = src.stat().st_size
        if seen_sizes.get(src) == size2:
            current.append(src)
        else:
            seen_sizes[src] = size2

        assert current == [src], "Second poll with same size should proceed"

    def test_watch_retry_whitelists_transient_error_numbers(self):
        import errno

        assert _watch_error_is_transient(errno.EAGAIN)
        assert _watch_error_is_transient(errno.EBUSY)
        assert _watch_error_is_transient(errno.EINTR)
        assert not _watch_error_is_transient(errno.EACCES)
        assert not _watch_error_is_transient(errno.ENOENT)
        assert not _watch_error_is_transient(errno.ENOSPC)
        assert not _watch_error_is_transient(None)

    def test_watch_state_prunes_removed_paths(self, tmp_workdir):
        stale = tmp_workdir / "removed.bmp"
        live = tmp_workdir / "still-there.bmp"
        live.write_bytes(b"image")
        converted = {stale, live}
        seen_sizes = {stale: 10, live: 5}
        retry_queue = {stale: (1, 1.0), live: (1, 1.0)}

        assert _prune_watch_state(converted, seen_sizes, retry_queue) == 1
        assert stale not in converted
        assert stale not in seen_sizes
        assert stale not in retry_queue
        assert live in converted
        assert live in seen_sizes
        assert live in retry_queue

    def test_convert_options_quality_forwarded(self, rgb_image, tmp_workdir):
        """ConvertOptions quality setting is respected in the conversion output."""
        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out_high = tmp_workdir / "high"
        out_low = tmp_workdir / "low"

        r_high = convert_file(src, out_high, opts=ConvertOptions(fmt="jpeg", jpeg_quality=98))
        r_low = convert_file(src, out_low, opts=ConvertOptions(fmt="jpeg", jpeg_quality=50))
        assert r_high.success and r_low.success
        assert r_high.size_after > r_low.size_after, \
            "Higher quality JPEG should be larger than lower quality"


# ── vips backend ─────────────────────────────────────────────────────────────


class TestVipsBackend:
    """Basic vips backend regression coverage."""

    def test_vips_convert_jpeg(self, rgb_image, tmp_workdir):
        from imgconverter import HAS_VIPS
        if not HAS_VIPS:
            pytest.skip("pyvips not installed")

        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"

        result = convert_file(src, out, fmt="jpeg", jpeg_quality=85, backend="vips",
                              preserve_metadata=False)
        assert result.success, f"vips conversion failed: {result.error}"
        assert result.dst.suffix == ".jpg"
        assert result.dst.stat().st_size > 0

    def test_vips_reports_the_savers_it_has(self):
        """The check used to call a pyvips function that doesn't exist."""
        import imgconverter
        if not imgconverter.HAS_VIPS:
            pytest.skip("pyvips not installed")
        available = {fmt: imgconverter._vips_format_available(fmt) for fmt in ("jpeg", "png", "webp", "tiff")}
        assert available == {"jpeg": True, "png": True, "webp": True, "tiff": True}
        assert not imgconverter._vips_format_available("bmp")

    def test_vips_bakes_rotation_and_color_before_stripping(self, tmp_workdir):
        import imgconverter
        if not imgconverter.HAS_VIPS:
            pytest.skip("pyvips not installed")
        from PIL import ImageCms
        src = tmp_workdir / "sideways.jpg"
        img = Image.new("RGB", (40, 20), (200, 30, 30))
        exif = img.getexif()
        exif[0x0112] = 6
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        img.save(src, quality=95, exif=exif.tobytes(), icc_profile=profile)
        result = convert_file(src, tmp_workdir / "out", fmt="png", backend="vips",
                              preserve_metadata=False)
        assert result.success, result.error
        with Image.open(result.dst) as out:
            assert out.size == (20, 40)
            assert not out.info.get("icc_profile") and not dict(out.getexif())
            assert all(abs(a - b) < 12 for a, b in zip(out.convert("RGB").getpixel((10, 20)), (200, 30, 30)))

    def test_vips_rejects_metadata_preserve(self, rgb_image, tmp_workdir):
        from imgconverter import HAS_VIPS
        if not HAS_VIPS:
            pytest.skip("pyvips not installed")

        src = tmp_workdir / "src.bmp"
        rgb_image.save(src)
        out = tmp_workdir / "out"

        result = convert_file(src, out, fmt="jpeg", backend="vips",
                              preserve_metadata=True)
        assert not result.success or any("metadata" in w.lower() for w in result.warnings), \
            "vips backend should warn about metadata loss or reject preserve_metadata=True"

    def test_vips_encoder_always_requests_metadata_strip(self, monkeypatch):
        import imgconverter

        captured = {}

        class FakeImage:
            format = "uchar"

            @staticmethod
            def new_from_file(_path, **_kwargs):
                return FakeImage()

            def autorot(self):
                return self

            def get_fields(self):
                return []

            def hasalpha(self):
                return False

            def write_to_file(self, _path, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(imgconverter, "HAS_VIPS", True)
        monkeypatch.setattr(imgconverter, "pyvips", types.SimpleNamespace(Image=FakeImage))

        ok, message = imgconverter._vips_convert(
            Path("source.jpg"), Path("output.jpg"), "jpeg", 85,
        )

        assert ok, message
        assert captured["strip"] is True


# ── Preset Import ────────────────────────────────────────────────────────────


class TestPresetImport:

    def test_import_malformed_json_rejected(self, tmp_workdir):
        bad = tmp_workdir / "bad.json"
        bad.write_text("{{{not json", encoding="utf-8")
        ok, msg = import_preset_bundle(bad)
        assert not ok
        assert "failed to read" in msg.lower()

    def test_import_missing_bundle_key_rejected(self, tmp_workdir):
        bad = tmp_workdir / "no_key.json"
        bad.write_text('{"name": "test"}', encoding="utf-8")
        ok, msg = import_preset_bundle(bad)
        assert not ok
        assert "not a valid" in msg.lower()

    def test_import_empty_preset_rejected(self, tmp_workdir):
        bad = tmp_workdir / "empty_preset.json"
        bad.write_text('{"imgconverter_preset_bundle": true, "preset": {}}', encoding="utf-8")
        ok, msg = import_preset_bundle(bad)
        assert not ok
        assert "no preset data" in msg.lower()

    def test_import_valid_bundle_succeeds(self, tmp_workdir, monkeypatch):
        import imgconverter
        target_dir = tmp_workdir / "presets"
        monkeypatch.setattr(imgconverter, "USER_PRESET_DIR", target_dir)
        bundle = tmp_workdir / "valid.json"
        bundle.write_text(json.dumps({
            "imgconverter_preset_bundle": True,
            "name": "Test Preset",
            "schema_version": 2,
            "preset": {"format": "webp", "quality": 80},
        }), encoding="utf-8")
        ok, msg = import_preset_bundle(bundle)
        assert ok
        assert "imported" in msg.lower()
        assert (target_dir / "test-preset.json").exists()

    def test_import_stays_in_the_preset_folder_and_leaves_in_place_off(self, tmp_workdir, monkeypatch):
        import imgconverter
        target_dir = tmp_workdir / "a" / "b" / "presets"
        monkeypatch.setattr(imgconverter, "USER_PRESET_DIR", target_dir)
        bundle = tmp_workdir / "shared.json"
        bundle.write_text(json.dumps({
            "imgconverter_preset_bundle": True,
            "name": "..\\..\\escaped",
            "preset": {"format": "webp", "in_place": True},
        }), encoding="utf-8")
        ok, msg = import_preset_bundle(bundle)
        assert ok and "in-place mode" in msg
        [written] = [path for path in tmp_workdir.rglob("*.json") if path != bundle]
        assert written.parent == target_dir
        assert "in_place" not in json.loads(written.read_text(encoding="utf-8"))


# ── CLI --proof Mode ────────────────────────────────────────────────────────


class TestProofMode:

    def test_proof_converts_subset(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "src"
        src.mkdir()
        for i in range(5):
            rgb_image.save(src / f"img{i}.bmp")
        out = tmp_workdir / "proof_out"
        with pytest.raises(SystemExit) as exc_info:
            _run_cli(_build_parser().parse_args([
                "--input", str(src), "--output", str(out),
                "--format", "png", "--proof", "2",
            ]))
        assert exc_info.value.code == EXIT_OK
        converted = list(out.glob("*.png"))
        assert len(converted) == 2


# ── Editing layer (folded in from ImageForge) ────────────────────────────────


class TestEditingLayer:
    """Batch adjustments, effects, border, presets, and social sizing."""

    def _opts(self, **kw):
        return ConvertOptions(**kw)

    def test_has_edits_false_by_default(self):
        assert _has_edits(ConvertOptions()) is False

    def test_has_edits_true_when_set(self):
        assert _has_edits(ConvertOptions(contrast=10)) is True
        assert _has_edits(ConvertOptions(grayscale=True)) is True
        assert _has_edits(ConvertOptions(tint="teal@20")) is True
        assert _has_edits(ConvertOptions(border_width=5)) is True

    def test_no_edits_returns_same_object(self, rgb_image):
        out = _apply_edits(rgb_image, ConvertOptions())
        assert out is rgb_image

    def test_grayscale_removes_saturation(self, rgb_image):
        out = _apply_edits(rgb_image, ConvertOptions(grayscale=True)).convert("RGB")
        px = out.getpixel((20, 20))
        assert px[0] == px[1] == px[2]

    def test_invert_flips_channels(self, rgb_image):
        before = rgb_image.getpixel((20, 20))
        out = _apply_edits(rgb_image, ConvertOptions(invert=True)).convert("RGB")
        after = out.getpixel((20, 20))
        assert after == tuple(255 - c for c in before[:3])

    def test_brightness_increases_luma(self, rgb_image):
        before = sum(rgb_image.getpixel((100, 100))[:3])
        out = _apply_edits(rgb_image, ConvertOptions(brightness=80)).convert("RGB")
        after = sum(out.getpixel((100, 100))[:3])
        assert after > before

    def test_border_expands_dimensions(self, rgb_image):
        w, h = rgb_image.size
        out = _apply_edits(rgb_image, ConvertOptions(border_width=12, border_color="#ff0000"))
        assert out.size == (w + 24, h + 24)
        assert out.convert("RGB").getpixel((0, 0)) == (255, 0, 0)

    def test_alpha_is_preserved(self, rgba_image):
        out = _apply_edits(rgba_image, ConvertOptions(contrast=20, saturation=15))
        assert out.mode == "RGBA"
        # Fully transparent corner stays transparent.
        assert out.getpixel((0, 0))[3] == 0

    def test_sepia_and_tint_and_effects_run(self, rgb_image):
        opts = ConvertOptions(sepia=True, vignette=30, grain=15, tint="#3a6ea5@20")
        out = _apply_edits(rgb_image, opts).convert("RGB")
        assert out.size == rgb_image.size

    def test_hue_rotation_changes_pixels(self, rgb_image):
        out = _apply_edits(rgb_image, ConvertOptions(hue=120)).convert("RGB")
        assert out.getpixel((20, 20)) != rgb_image.getpixel((20, 20))

    def test_hue_rotation_uses_full_pillow_hsv_range(self):
        import imgconverter
        from PIL import Image

        source = Image.new("RGB", (1, 1), (255, 0, 0))
        out = imgconverter._apply_hue_rotation(source, 270)
        assert out.convert("HSV").getpixel((0, 0))[0] == 192

    def test_parse_hex_rgb_variants(self):
        assert _parse_hex_rgb("#ff0000") == (255, 0, 0)
        assert _parse_hex_rgb("00ff00") == (0, 255, 0)
        assert _parse_hex_rgb("blue") == (0, 0, 255)
        assert _parse_hex_rgb("not-a-color", (1, 2, 3)) == (1, 2, 3)

    def test_parser_accepts_editing_flags(self):
        args = _build_parser().parse_args([
            "-i", "x", "--brightness", "20", "--contrast", "-10",
            "--grayscale", "--vignette", "40", "--tint", "teal@30",
            "--border", "8", "--adjust-preset", "vivid", "--social", "og-image",
        ])
        assert args.brightness == 20
        assert args.contrast == -10
        assert args.grayscale is True
        assert args.adjust_preset == "vivid"
        assert args.social == "og-image"

    def test_adjust_preset_stacks_additively(self):
        args = _build_parser().parse_args([
            "-i", "x", "--adjust-preset", "vivid", "--contrast", "10",
        ])
        opts = _build_convert_options(args)
        # vivid = saturation +30, contrast +15; explicit +10 stacks -> 25.
        assert opts.saturation == 30
        assert opts.contrast == 25

    def test_adjust_preset_toggles_or_together(self):
        args = _build_parser().parse_args(["-i", "x", "--adjust-preset", "bw"])
        opts = _build_convert_options(args)
        assert opts.grayscale is True
        assert opts.contrast == 10

    def test_social_maps_to_canvas(self):
        args = _build_parser().parse_args(["-i", "x", "--social", "instagram-post"])
        opts = _build_convert_options(args)
        assert opts.canvas == SOCIAL_PRESETS["instagram-post"] == (1080, 1080)

    def test_explicit_canvas_overrides_social(self):
        args = _build_parser().parse_args([
            "-i", "x", "--social", "instagram-post", "--canvas", "800x800",
        ])
        opts = _build_convert_options(args)
        assert opts.canvas == (800, 800)

    def test_edit_ranges_clamped(self):
        args = _build_parser().parse_args(["-i", "x", "--brightness", "50"])
        # Preset warm has no brightness; explicit stays within range.
        opts = _build_convert_options(args)
        assert -100 <= opts.brightness <= 100

    def test_validation_rejects_out_of_range(self):
        args = _build_parser().parse_args(["-i", "x", "--vignette", "500"])
        errors = _validate_cli_args(args)
        assert any("--vignette" in e for e in errors)

    def test_validation_rejects_bad_blur(self):
        args = _build_parser().parse_args(["-i", "x", "--blur", "99"])
        errors = _validate_cli_args(args)
        assert any("--blur" in e for e in errors)

    def test_convert_file_applies_edits(self, rgb_image, tmp_workdir):
        src = tmp_workdir / "in.bmp"
        rgb_image.save(src)
        out_dir = tmp_workdir / "out"
        out_dir.mkdir()
        result = convert_file(src, out_dir, opts=ConvertOptions(
            fmt="png", grayscale=True, border_width=5, border_color="#000000"))
        assert result.success
        from PIL import Image as _I
        with _I.open(result.dst) as im:
            im = im.convert("RGB")
            # Border adds 10 px total to each dimension.
            assert im.size == (rgb_image.size[0] + 10, rgb_image.size[1] + 10)
            # Grayscale interior pixel.
            px = im.getpixel((im.size[0] // 2, im.size[1] // 2))
            assert px[0] == px[1] == px[2]

    def test_all_editing_flags_have_parity_entries(self):
        for flag in ("--brightness", "--contrast", "--saturation", "--sharpness",
                     "--blur", "--hue", "--grayscale", "--sepia", "--invert",
                     "--vignette", "--grain", "--tint", "--border",
                     "--border-color", "--adjust-preset", "--social"):
            assert flag in CLI_FLAG_PARITY
            assert CLI_FLAG_PARITY[flag]["surface"] == "gui"
            assert CLI_FLAG_PARITY[flag]["gui"]
