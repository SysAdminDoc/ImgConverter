#!/usr/bin/env python3
"""
ImgConverter v3.9.3 - Universal image batch converter
Scans directories recursively and converts JPEG, PNG, HEIC, AVIF, WebP,
JPEG XL, RAW, TIFF, BMP, JPEG 2000, QOI, and ICO files to JPEG, PNG,
WebP, AVIF, TIFF, or JPEG XL. Auto-detects optimal format: PNG for
images with transparency, JPEG for photos. Preserves EXIF, ICC, and
XMP. CLI + GUI parity. See ROADMAP.md for current planning state.
"""

import multiprocessing
multiprocessing.freeze_support()

import errno
import functools
from array import array
import atexit
import queue
import re
import secrets
import stat
import struct
import sys, os, subprocess, importlib, platform, ctypes, argparse, shutil, tempfile, shlex, math
import contextlib
import importlib.util
from contextlib import contextmanager
from pathlib import Path

# numpy's math library reserves about 750 MB per process for threads this app
# never uses, which adds up fast with --use-processes. Set before numpy loads.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


def _branding_icon_path() -> Path:
    candidates = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "icon.png")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "icon.png")
    current = Path(__file__).resolve()
    candidates.extend([current.parent / "icon.png", current.parent.parent / "icon.png", current.parent.parent.parent / "icon.png"])
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path("icon.png")


APP_VERSION = "3.9.3"
REPORT_SCHEMA_VERSION = 1
SUPPORT_BUNDLE_SCHEMA = 1
PERFORMANCE_EVIDENCE_SCHEMA = 1

GUI_LOCALE_OPTIONS = (
    ("system", "System default"),
    ("en", "English"),
    ("es", "Español"),
)
GUI_LOCALE_NAMES = {code: label for code, label in GUI_LOCALE_OPTIONS}
GUI_LOCALE_SETTING = "gui_locale"
# A half-done catalog mixes two languages on every page, so it isn't offered.
GUI_LOCALE_MIN_DONE = 0.95

# Structured exit-code matrix — documented in README + man-page-style.
# CI / cron / Ansible scripts can branch on these without parsing log output.
EXIT_OK              = 0   # all files converted
EXIT_PARTIAL_FAILURE = 1   # some files failed, some succeeded
EXIT_INPUT_ERROR     = 2   # bad CLI args / missing input directory / unwritable output
EXIT_DEP_MISSING     = 3   # required Python module or optional codec missing
EXIT_DISK_FULL       = 4   # output medium ran out of space mid-run
EXIT_CANCELLED       = 5   # user pressed Ctrl-C / Cancel button
EXIT_TOTAL_FAILURE   = 6   # every file in batch failed

# Decode budgets protect every built-in decoder from hostile dimensions and
# compressed inputs that expand far beyond their on-disk size.  The CLI/GUI
# can raise or lower these values explicitly for trusted large-image work.
DEFAULT_MAX_PIXELS = 64_000_000
DEFAULT_MAX_DECODED_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_FRAMES = 256
DEFAULT_MAX_DECODE_SECONDS = 0.0  # disabled unless explicitly requested
ERROR_CODE_RESOURCE_LIMIT = 1001

# Dependency floors. Pillow 13.0 closes the critical advisories against 12.x
# (https://github.com/python-pillow/Pillow/security/advisories), and
# pillow-heif 1.9.0 is the first with libheif 1.23.7, a security release.
DEP_FLOORS = {
    "PIL":          ("Pillow",             "13.0.0"),
    "pillow_heif":  ("pillow-heif",        "1.9.0"),
    "PyQt6":        ("PyQt6",              "6.10"),
    "rawpy":        ("rawpy",              "0.28.0"),    # optional
    "pillow_jxl":   ("pillow-jxl-plugin",  "1.3.6"),     # optional
    "c2pa":         ("c2pa-python",        "0.35"),       # optional
    "watchdog":     ("watchdog",           "6.0"),        # optional
    "imagecodecs":  ("imagecodecs",        "2026.11.11"), # optional
    "resvg_py":     ("resvg-py",           "0.6.0"),      # optional
    "pypdfium2":    ("pypdfium2",          "5.16.0"),     # optional
}
REQUIRED_DEPS = ("PIL", "pillow_heif", "PyQt6")
OPTIONAL_DEPS = ("rawpy", "pillow_jxl", "c2pa", "watchdog", "imagecodecs", "resvg_py", "pypdfium2")

_CLI_ONLY_EXACT_FLAGS = frozenset({
    "--input", "-i", "--files", "--support-bundle",
    "--backend-info", "--backend-benchmark", "--format-matrix",
    "--install-deps", "--version", "--list-presets", "--list-plugins",
    "--history", "--help", "-h", "--trust-plugin", "--untrust-plugin",
    "--watch", "--watch-interval", "--register-shell", "--unregister-shell",
    "--stdin-files", "--stdin-null", "--clear-cache", "--export-preset",
    "--import-preset", "--dry-run", "--proof", "--progress",
})
_CLI_ONLY_VALUE_FLAGS = frozenset({
    "--input", "--files", "--support-bundle", "--backend-benchmark",
    "--trust-plugin", "--untrust-plugin", "--watch-interval",
    "--import-preset",
})


def _is_cli_only_argv(argv) -> bool:
    """Return whether argv requests a headless/admin surface instead of the GUI."""
    args = list(argv)[1:]
    return any(
        arg in _CLI_ONLY_EXACT_FLAGS
        or any(arg.startswith(f"{flag}=") for flag in _CLI_ONLY_VALUE_FLAGS)
        for arg in args
    )


_CLI_ONLY = _is_cli_only_argv(sys.argv)


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"))


def _install_deps(include_optional: bool = False) -> int:
    """Install required (and optionally optional) deps via pip. Returns exit code."""
    if _is_frozen():
        print(
            "[install-deps] Refusing to run pip from a packaged executable.\n"
            "  Install dependencies from a Python source checkout instead:\n"
            "      python -m pip install -r requirements.txt",
            file=sys.stderr,
        )
        return EXIT_INPUT_ERROR
    targets = REQUIRED_DEPS + (OPTIONAL_DEPS if include_optional else ())
    failed = []
    for module in targets:
        pkg, floor = DEP_FLOORS[module]
        spec = f"{pkg}>={floor}"
        print(f"[install-deps] {spec} …", flush=True)
        ok = False
        for cmd_extra in ([], ["--user"]):
            try:
                subprocess.check_call(
                    [sys.executable, "-m", "pip", "install", "--upgrade", spec] + cmd_extra
                )
                ok = True
                break
            except subprocess.CalledProcessError:
                continue
        if not ok:
            failed.append(spec)
            print(
                f"[install-deps] FAILED: {spec}\n"
                f"  If on a PEP 668 system (Debian/Ubuntu), use a virtualenv:\n"
                f"  python -m venv .venv && .venv/bin/pip install -r requirements.txt",
                file=sys.stderr,
            )
    if failed:
        print(f"[install-deps] {len(failed)} package(s) failed to install.", file=sys.stderr)
        return EXIT_DEP_MISSING
    print("[install-deps] All targets installed.")
    return 0


def _check_required_deps_or_exit():
    """Verify required deps are importable; print actionable install hint if not."""
    missing = []
    for module in REQUIRED_DEPS:
        if _CLI_ONLY and module == "PyQt6":
            continue
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(DEP_FLOORS[module][0])
    if missing:
        print(
            f"[imgconverter] Missing required dependencies: {', '.join(missing)}\n"
            f"  Install all required + optional deps with:\n"
            f"      {sys.executable} -m imgconverter --install-deps\n"
            f"  Or manually:\n"
            f"      pip install -r requirements.txt",
            file=sys.stderr,
        )
        sys.exit(3)


def _warn_below_floor():
    """Warn (don't exit) when an installed dep is older than the documented floor."""
    try:
        from packaging.version import Version
    except ImportError:
        return  # packaging is bundled with pip; if missing, skip the check
    for module, (pkg, floor) in DEP_FLOORS.items():
        try:
            mod = importlib.import_module(module)
        except ImportError:
            continue
        installed = getattr(mod, "__version__", None)
        if not installed:
            continue
        try:
            if Version(installed) < Version(floor):
                print(
                    f"[imgconverter] WARNING: {pkg} {installed} is below the documented "
                    f"floor of {floor}. Older versions have known security holes. "
                    f"Run: imgconverter --install-deps",
                    file=sys.stderr,
                )
        except Exception:
            pass


# Allow `--install-deps` to run before any heavy imports.
if "--install-deps" in sys.argv:
    sys.exit(_install_deps(include_optional=True))

_check_required_deps_or_exit()

import io
import time
import json
import zipfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as wait_for_futures
from collections.abc import Callable
from dataclasses import dataclass, field, fields as dataclass_fields, replace

# Parts that work without Qt or this module. The names below stay as they were.
from imgconverter_lib import dedup as _dedup, state as _state, update as _update

from PIL import (
    Image, ImageChops, ImageCms, ImageOps, PngImagePlugin, TiffImagePlugin, UnidentifiedImageError,
)
import pillow_heif
from pillow_heif import register_heif_opener
from PIL import ImageFile, JpegImagePlugin

register_heif_opener()

_PILLOW_JPEG_SAVE = JpegImagePlugin._save
_JPEG_ROOM_LOCK = threading.Lock()


def _save_jpeg_with_room(im, fp, filename):
    """Pillow's JPEG writer, with room for the whole file when it needs it.

    With ``optimize`` or ``progressive``, libjpeg writes the file in one piece.
    Pillow's buffer for that holds one byte per pixel, two from quality 95, but
    noise and very detailed photos need up to three, and the save fails with
    "broken data stream". Those few are written again with a bigger buffer.
    """
    try:
        start = fp.tell()
    except (AttributeError, OSError):
        start = None
    try:
        _PILLOW_JPEG_SAVE(im, fp, filename)
        return
    except OSError:
        info = getattr(im, "encoderinfo", {})
        whole = info.get("optimize") or info.get("progressive") or info.get("progression")
        if start is None or not whole:
            raise
    fp.seek(start)
    fp.truncate()
    with _JPEG_ROOM_LOCK:
        before = ImageFile.MAXBLOCK
        ImageFile.MAXBLOCK = max(before, 4 * im.size[0] * im.size[1] + (1 << 20))
        try:
            _PILLOW_JPEG_SAVE(im, fp, filename)
        finally:
            ImageFile.MAXBLOCK = before


Image.register_save(JpegImagePlugin.JpegImageFile.format, _save_jpeg_with_room)

# AVIF — Pillow 11.3+ ships native libaom/dav1d AVIF support. Prefer it
# over pillow_heif's AVIF path (which itself was deprecated in
# pillow_heif 1.0). Smaller binary footprint, no x265 GPL surface, and
# pillow_heif >=1.3 no longer offers an AVIF encoder at all.
HAS_AVIF = False
try:
    from PIL import AvifImagePlugin  # noqa: F401  registers .avif handler
    HAS_AVIF = "AVIF" in Image.SAVE
except ImportError:
    HAS_AVIF = False


@functools.lru_cache(maxsize=1)
def _avif_encoders() -> tuple[str, ...]:
    """The AVIF encoders this Pillow build can use. Pillow's own wheels carry only aom."""
    if not HAS_AVIF:
        return ()
    try:
        from PIL import _avif

        return tuple(name for name in ("aom", "rav1e", "svt") if _avif.encoder_codec_available(name))
    except (ImportError, AttributeError):
        return ()


def _usable_avif_codec(codec: str | None) -> tuple[str | None, str]:
    """The encoder to name to Pillow (None for its default), and a note when the choice can't be used."""
    if not codec or codec == "auto":
        return None, ""
    if codec in _avif_encoders():
        return codec, ""
    return None, f"avif: {codec} isn't in this Pillow build, so Pillow's default encoder was used"

try:
    _opts = pillow_heif.options
    if hasattr(_opts, "DECODE_THREADS"):
        _opts.DECODE_THREADS = max(1, os.cpu_count() or 1)
    # Pillow's built-in DecompressionBomb checks are global and use a fixed
    # warning/error threshold.  ImgConverter applies its own per-conversion
    # policy instead, so a trusted caller can explicitly choose a larger
    # budget without being stopped by Pillow's unrelated default.
    Image.MAX_IMAGE_PIXELS = None
except Exception as _heif_sec_err:
    print(f"[WARN] HEIF security limits could not be set: {_heif_sec_err}", file=sys.stderr)


def _configure_heif_security_limit(max_pixels: int = DEFAULT_MAX_PIXELS) -> None:
    """Apply the active pixel ceiling to libheif when that API is available."""
    set_limits = getattr(pillow_heif, "set_security_limits", None)
    if not callable(set_limits):
        return
    set_limits(max_image_size_pixels=int(max_pixels))


try:
    _configure_heif_security_limit()
except Exception as _heif_limit_err:
    print(f"[WARN] HEIF security limits could not be set: {_heif_limit_err}", file=sys.stderr)

# Optional: JPEG XL plugin (registers into Pillow automatically on import)
HAS_JXL = False
try:
    import pillow_jxl  # noqa: F401
    HAS_JXL = True
except ImportError:
    pass

# Optional: RAW format support via rawpy (wraps libraw)
HAS_RAWPY = False
try:
    import rawpy
    HAS_RAWPY = True
except ImportError:
    pass

# Optional: SVG through resvg and PDF pages through PDFium. Both are imported
# only by the decoder helper, so a missing or broken one costs nothing here.
HAS_RESVG = importlib.util.find_spec("resvg_py") is not None
HAS_PDFIUM = importlib.util.find_spec("pypdfium2") is not None


# Optional: ExifTool for full metadata transport (MakerNotes, GPS sub-IFDs, IPTC,
# sidecar XMP, etc.) — Pillow's EXIF model drops these silently, which is the #1
# community complaint about HEIC->JPG converters. See ROADMAP Appendix A3.
EXIFTOOL_PATH = shutil.which("exiftool")
HAS_EXIFTOOL = EXIFTOOL_PATH is not None
# 13.20 to 13.67 run Perl code hidden in a photo's tags while copying them
# (CVE-2026-151084). An older ExifTool is asked nothing about a photo.
EXIFTOOL_MIN_VERSION = (13, 68)
# Why the ExifTool found can't be used, once it has said its version.
_exiftool_refused: str | None = None

# Optional pyvips backend — streaming pipeline that beats Pillow on >100 MP
# scans because it tile-processes instead of holding the full bitmap.
HAS_VIPS = False
try:
    import pyvips  # noqa: F401
    # Its operation cache keeps source files open after a conversion.
    pyvips.cache_set_max(0)
    HAS_VIPS = True
except (ImportError, OSError):
    pyvips = None

VIPS_OUTPUT_EXTS = {
    "jpeg": ".jpg",
    "png": ".png",
    "webp": ".webp",
    "avif": ".avif",
    "tiff": ".tiff",
    "jxl": ".jxl",
}
VIPS_SAVERS = {
    "jpeg": "jpegsave",
    "png": "pngsave",
    "webp": "webpsave",
    "avif": "heifsave",
    "tiff": "tiffsave",
    "jxl": "jxlsave",
}


# libvips 8.18 reads and writes the gain map of an Ultra HDR JPEG.
UHDR_READY = HAS_VIPS and pyvips.type_find("VipsForeignSave", "uhdrsave") != 0


def _vips_format_available(fmt: str) -> bool:
    """Return whether the installed libvips build has a saver for fmt."""
    if not HAS_VIPS or fmt not in VIPS_SAVERS:
        return False
    return pyvips.type_find("VipsForeignSave", VIPS_SAVERS[fmt]) != 0


def _open_with_vips(src: Path):
    """Open with libvips, or through Pillow for types libvips can't read (BMP, ICO)."""
    def opened(access: str):
        # Without fail_on a cut-off file turns gray where its data ends.
        return pyvips.Image.new_from_file(str(src), access=access, fail_on="truncated")

    try:
        image = opened("sequential")
        if "orientation" in image.get_fields() and image.get("orientation") > 1:
            # Turning a photo reads it out of order.
            return opened("random")
        return image
    except pyvips.Error:
        img, _meta = _open_image(src)
        with img:
            upright = ImageOps.exif_transpose(img)
            pixels = upright.convert("RGBA" if has_transparency(upright) else "RGB")
        return pyvips.Image.new_from_memory(
            pixels.tobytes(), pixels.width, pixels.height, len(pixels.getbands()), "uchar",
        ).copy(interpretation="srgb")


def _tiff_is_cut_off(img: Image.Image) -> bool:
    """True when an opened TIFF file ends before its pixels do.

    libvips fills what's missing from an uncompressed file with black and
    reports nothing.
    """
    tags = getattr(img, "tag_v2", None)
    if not tags:
        return False
    size = os.path.getsize(img.filename)
    for starts, lengths in ((273, 279), (324, 325)):
        pairs = zip(tags.get(starts) or (), tags.get(lengths) or ())
        if any(start + length > size for start, length in pairs):
            return True
    return False


def _vips_convert(
    src: Path, dst: Path, fmt: str, quality: int, background: str = "white",
) -> tuple[bool, str]:
    """Fast-path conversion through libvips. Returns (ok, msg)."""
    if not HAS_VIPS:
        return False, "pyvips not installed"
    try:
        # The save below drops all metadata, so bake in what the tags describe:
        # which way is up, and what the color numbers mean.
        image = _open_with_vips(src).autorot()
        deep = image.format not in ("uchar", "char")
        if "icc-profile-data" in image.get_fields():
            image = image.icc_transform("srgb", embedded=True, depth=16 if deep else 8)
        if fmt == "jpeg" and image.hasalpha():
            # The JPEG saver would put see-through areas on black.
            image = image.colourspace("srgb").flatten(background=list(_parse_color(_solid_color(background))[:3]))
        save_args = {}
        if fmt == "jpeg":
            save_args["Q"] = quality
        elif fmt == "webp":
            save_args["Q"] = quality
        elif fmt == "avif":
            save_args["Q"] = quality
        elif fmt == "png":
            save_args["compression"] = 6
        elif fmt == "tiff":
            save_args["compression"] = "none"
        # The vips backend is only available through the CLI's explicit
        # strip-metadata acknowledgment. Keep that privacy contract true at
        # the encoder boundary instead of relying on caller-side validation.
        save_args["strip"] = True
        image.write_to_file(str(dst), **save_args)
        return True, "depth: the original was reduced to 8-bit" if deep and fmt in ("jpeg", "webp") else ""
    except Exception as e:
        return False, str(e)


_write_text_atomic = _state.write_text_atomic


# Optional ffmpeg-quality-metrics / butteraugli for objective quality check.
HAS_FQM = shutil.which("ffmpeg-quality-metrics") is not None
BUTTERAUGLI_PATH = shutil.which("butteraugli")
C2PATOOL_PATH = shutil.which("c2patool")
FFPROBE_PATH = shutil.which("ffprobe")

HAS_C2PA_PYTHON = False
try:
    import c2pa as _c2pa_mod
    HAS_C2PA_PYTHON = True
except ImportError:
    _c2pa_mod = None


def _verify_c2pa(path: Path) -> dict[str, object] | None:
    """Verify C2PA manifest. Prefers c2pa-python SDK, falls back to c2patool subprocess."""
    if HAS_C2PA_PYTHON:
        return _verify_c2pa_sdk(path)
    if C2PATOOL_PATH:
        return _verify_c2pa_tool(path)
    return None


def _verify_c2pa_sdk(path: Path) -> dict[str, object] | None:
    """Verify C2PA via the c2pa-python SDK (no subprocess)."""
    reader = None
    try:
        reader = _c2pa_mod.Reader.try_create(str(path))
        if reader is None:
            return {"status": "no-manifest"}
        manifest_json = reader.json()
        manifest = json.loads(manifest_json) if isinstance(manifest_json, str) else manifest_json
        claim_gen = None
        manifest_count = 0
        if isinstance(manifest, dict):
            active = manifest.get("active_manifest")
            manifests = manifest.get("manifests", {})
            manifest_count = len(manifests) if isinstance(manifests, dict) else 0
            if active and isinstance(manifests, dict):
                am = manifests.get(active, {})
                claim_gen = am.get("claim_generator")
        state = reader.get_validation_state()
        if state is None:
            status = "not-verified"
        else:
            status = "invalid" if "error" in state.lower() or "invalid" in state.lower() else "verified"
        return {
            "status": status,
            "claim_generator": _redact_text(claim_gen) if claim_gen else None,
            "manifest_count": manifest_count,
        }
    except Exception as e:
        return {"status": "not-verified", "error": _redact_text(str(e)[:200])}
    finally:
        if reader is not None and hasattr(reader, "close"):
            try:
                reader.close()
            except Exception as close_error:
                _diag_log(f"c2pa reader close failed: {close_error}", level="WARNING")


def _run_tool(command, *, timeout=None, stdin_text: str | None = None, cwd=None):
    """Run a helper program: no console window, no inherited stdin, UTF-8 output.

    Pass ``cwd`` and bare file names to tools that can't read Unicode paths on
    Windows (jpegoptim, jpegtran, pngquant).
    """
    stdin = {"stdin": subprocess.DEVNULL} if stdin_text is None else {"input": stdin_text}
    return subprocess.run(
        [str(part) for part in command],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, cwd=None if cwd is None else str(cwd),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **stdin,
    )


def _exiftool_line(argument: str) -> str:
    """One line of an ExifTool argument file. Line breaks need its C-string form."""
    if "\n" not in argument and "\r" not in argument:
        return argument
    escaped = argument.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    return "#[CSTR]" + escaped


class _ExifToolTooOld(Exception):
    pass


class _ExifTool:
    """A running ExifTool that answers one request at a time.

    Starting ExifTool takes about 100 times longer than one request. Arguments go
    in as UTF-8 on stdin, because on a Windows command line it sees "?" for every
    character outside the system code page. It ends by itself when stdin closes,
    so nothing is left behind if this app stops or crashes.
    """

    def __init__(self):
        # Counting starts at random, so no file name can imitate the marker
        # that ends an answer.
        self.answered = secrets.randbelow(10 ** 9)
        self.process = subprocess.Popen(
            [EXIFTOOL_PATH, "-stay_open", "True", "-@", "-",
             "-common_args", "-charset", "filename=UTF8"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            # Its working folder can't be deleted while it runs.
            cwd=os.path.dirname(EXIFTOOL_PATH) or None,
            # A wrapper script's children share the group, so they end together.
            start_new_session=os.name != "nt",
        )
        # Read apart from the answers: ExifTool stops when either pipe is full.
        self.errors: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self.error_reader = threading.Thread(target=self._collect_errors, daemon=True)
        self.error_reader.start()
        try:
            version = self.ask(["-ver"], 15).stdout.strip()
        except BaseException:
            self.close()
            raise
        if tuple(int(part) for part in re.findall(r"\d+", version)[:2]) < EXIFTOOL_MIN_VERSION:
            self.close()
            raise _ExifToolTooOld(
                f"ExifTool {version or '(unknown version)'} is too old to use safely. "
                f"{'.'.join(map(str, EXIFTOOL_MIN_VERSION))} or newer is needed, from exiftool.org"
            )

    def _collect_errors(self) -> None:
        for line in iter(self.process.stderr.readline, b""):
            self.errors.put(line)
        self.errors.put(b"")

    def ask(self, arguments, timeout: float) -> subprocess.CompletedProcess:
        number = self.answered + 1
        lines = [*map(str, arguments), "-echo4", f"{{done{number}:${{status}}}}", f"-execute{number}"]
        timed_out = threading.Event()

        def give_up():
            timed_out.set()
            self._kill()

        timer = threading.Timer(timeout, give_up)
        timer.daemon = True
        timer.start()
        try:
            self.process.stdin.write(
                "".join(_exiftool_line(line) + "\n" for line in lines).encode("utf-8", "replace"))
            self.process.stdin.flush()
            output, _ = self._read_until(self.process.stdout.readline, f"{{ready{number}}}")
            errors, end = self._read_until(self.errors.get, f"{{done{number}:")
        except OSError as exc:
            if timed_out.is_set():
                raise subprocess.TimeoutExpired("exiftool", timeout) from exc
            raise
        finally:
            timer.cancel()
        self.answered = number
        status = end.rstrip("}")
        # ExifTool before 12.10 doesn't fill in the status.
        code = int(status) if status.isdigit() else int("Error" in errors)
        return subprocess.CompletedProcess(list(arguments), code, output, errors)

    @staticmethod
    def _read_until(next_line, marker: str) -> tuple[str, str]:
        lines = []
        for raw in iter(next_line, b""):
            line = raw.decode("utf-8", "replace")
            before, found, after = line.partition(marker)
            lines.append(before if found else line)
            if found:
                return "".join(lines), after.strip()
        raise OSError("ExifTool stopped unexpectedly")

    def _kill(self) -> None:
        """End ExifTool and anything it started.

        Behind a wrapper script the real ExifTool is a child, and it keeps
        the pipes open after the wrapper alone is killed.
        """
        if os.name == "nt":
            # /T follows the parent links, so it has to run before the parent ends.
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(self.process.pid)],
                capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, 9)
        with contextlib.suppress(OSError):
            self.process.kill()

    def close(self) -> None:
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._kill()
            self.process.wait()
        # Its reader ends with the process. Closing earlier would wait for it.
        self.error_reader.join(timeout=2)
        if not self.error_reader.is_alive():
            self.process.stderr.close()


EXIFTOOL_IDLE_SECONDS = 20
_exiftool_idle: list[_ExifTool] = []
_exiftool_lock = threading.Lock()
_exiftool_timer: threading.Timer | None = None


def _close_idle_exiftool() -> None:
    with _exiftool_lock:
        sessions = list(_exiftool_idle)
        _exiftool_idle.clear()
    for session in sessions:
        session.close()


def _run_exiftool(arguments, *, timeout: float = 30) -> subprocess.CompletedProcess:
    """Run one ExifTool command in a process that's kept for the next one."""
    global _exiftool_timer, _exiftool_refused
    while True:
        if _exiftool_refused:
            return subprocess.CompletedProcess(list(arguments), 1, "", _exiftool_refused)
        with _exiftool_lock:
            session = _exiftool_idle.pop() if _exiftool_idle else None
        reused = session is not None
        try:
            session = session or _ExifTool()
        except _ExifToolTooOld as exc:
            _exiftool_refused = str(exc)
            _diag_log(_exiftool_refused, level="WARNING")
            continue
        try:
            answer = session.ask(arguments, timeout)
        except BaseException as exc:
            session.close()
            # One that died while it was idle says nothing about this request.
            if reused and isinstance(exc, OSError):
                continue
            raise
        break
    with _exiftool_lock:
        _exiftool_idle.append(session)
        if _exiftool_timer is not None:
            _exiftool_timer.cancel()
        _exiftool_timer = threading.Timer(EXIFTOOL_IDLE_SECONDS, _close_idle_exiftool)
        _exiftool_timer.daemon = True
        _exiftool_timer.start()
    return answer


def _verify_c2pa_tool(path: Path) -> dict[str, object] | None:
    """Verify C2PA via c2patool subprocess (fallback when c2pa-python not installed)."""
    try:
        proc = _run_tool([C2PATOOL_PATH, path, "--detailed"], timeout=15)
        if proc.returncode == 0:
            try:
                manifest = json.loads(proc.stdout)
                if isinstance(manifest, dict):
                    validation_state = str(manifest.get("validation_state", "")).strip().lower()
                    if validation_state and validation_state not in {"valid", "verified", "passed", "success", "ok"}:
                        return {
                            "status": "invalid",
                            "error": _redact_text(validation_state[:200]),
                        }
                    validation_status = manifest.get("validation_status", [])
                    if isinstance(validation_status, dict):
                        validation_status = [validation_status]
                    if isinstance(validation_status, list):
                        failed_statuses = []
                        for entry in validation_status:
                            value = entry.get("status") if isinstance(entry, dict) else entry
                            if value is None and isinstance(entry, dict):
                                value = entry.get("state")
                            normalized = str(value or "").strip().lower()
                            if normalized and normalized not in {"valid", "verified", "passed", "success", "ok"}:
                                failed_statuses.append(normalized)
                        if failed_statuses:
                            return {
                                "status": "invalid",
                                "error": _redact_text(", ".join(failed_statuses)[:200]),
                            }
                claim_gen = None
                if isinstance(manifest, dict):
                    active = manifest.get("active_manifest")
                    if active and isinstance(manifest.get("manifests"), dict):
                        am = manifest["manifests"].get(active, {})
                        claim_gen = am.get("claim_generator")
                return {
                    "status": "verified",
                    "claim_generator": _redact_text(claim_gen) if claim_gen else None,
                    "manifest_count": len(manifest.get("manifests", {})) if isinstance(manifest, dict) else 0,
                }
            except (json.JSONDecodeError, KeyError):
                return {"status": "not-verified", "error": "c2patool returned invalid JSON"}
        elif "no claim found" in (proc.stderr or proc.stdout or "").lower():
            return {"status": "no-manifest"}
        else:
            return {
                "status": "invalid",
                "error": _redact_text((proc.stderr or proc.stdout or "c2patool error").strip()[:200]),
            }
    except subprocess.TimeoutExpired:
        return {"status": "not-verified", "error": "c2patool timed out"}
    except Exception as e:
        return {"status": "not-verified", "error": _redact_text(str(e)[:200])}


_QUALITY_WARNING_EMITTED = False


def _quality_warning(message: str) -> None:
    global _QUALITY_WARNING_EMITTED
    if not _QUALITY_WARNING_EMITTED:
        print(f"[WARN] quality verification unavailable: {message}", file=sys.stderr)
        _QUALITY_WARNING_EMITTED = True


def _metric_average(value) -> float | None:
    if isinstance(value, dict):
        value = value.get("average")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _verify_quality(src: Path, dst: Path) -> str | None:
    """Return a one-line quality summary string, or None if no tool is available."""
    if BUTTERAUGLI_PATH:
        try:
            pr = _run_tool([BUTTERAUGLI_PATH, src, dst], timeout=30)
            if pr.returncode == 0:
                return f"butteraugli: {pr.stdout.strip().splitlines()[-1]}"
        except Exception as e:
            _quality_warning(f"butteraugli failed: {e}")
    if HAS_FQM:
        try:
            pr = _run_tool(
                ["ffmpeg-quality-metrics", dst, src, "-m", "psnr", "ssim"], timeout=60,
            )
            if pr.returncode == 0:
                # ffmpeg-quality-metrics outputs JSON
                data = json.loads(pr.stdout)
                psnr = _metric_average(data.get("global", {}).get("psnr", {}).get("psnr_avg"))
                ssim = _metric_average(data.get("global", {}).get("ssim", {}).get("ssim_avg"))
                if psnr is not None and ssim is not None:
                    return f"ffmpeg-quality-metrics: PSNR={psnr:.2f}dB SSIM={ssim:.4f}"
                _quality_warning("ffmpeg-quality-metrics returned incomplete metrics")
            else:
                _quality_warning((pr.stderr or pr.stdout or "ffmpeg-quality-metrics failed").strip()[:200])
        except Exception as e:
            _quality_warning(f"ffmpeg-quality-metrics failed: {e}")
    return None


def build_backend_info(benchmark_path: Path | None = None) -> dict[str, object]:
    """Return a structured capability report for conversion backends."""
    backends: dict[str, dict[str, object]] = {
        "pillow": {
            "available": True,
            "default": True,
            "status": "stable",
            "memory_behavior": "Whole-image decode/process/write; safest fidelity path.",
            "features": {
                "metadata": {"supported": True, "note": "EXIF/ICC/XMP via Pillow; fuller tag copy when ExifTool is available"},
                "resize": {"supported": True, "note": "Lanczos resize and scale modes"},
                "watermark": {"supported": True, "note": "Text or PNG overlay"},
                "canvas": {"supported": True, "note": "Padding with transparent, hex, or named color"},
                "tone_map": {"supported": True, "note": "numpy-backed HDR tone mapping"},
                "icc": {"supported": True, "note": "ICC passthrough, sRGB conversion, and override"},
                "avif": {"supported": HAS_AVIF, "note": "Pillow native AVIF encoder"},
                "jxl": {"supported": HAS_JXL, "note": "Requires pillow-jxl-plugin"},
            },
            "formats": {
                "jpeg": True,
                "png": True,
                "webp": True,
                "avif": HAS_AVIF,
                "tiff": True,
                "jxl": HAS_JXL,
                "htj2k": _htj2k_codec() is not None,
            },
        },
        "vips": {
            "available": HAS_VIPS,
            "default": False,
            "status": "experimental",
            "memory_behavior": "Tile/stream oriented; intended for huge images when fidelity extras are not needed.",
            "features": {
                "metadata": {"supported": False, "note": "Current integration requires --strip-metadata to acknowledge loss"},
                "resize": {"supported": False, "note": "Not wired through ImgConverter's resize pipeline"},
                "watermark": {"supported": False, "note": "Not wired through ImgConverter's watermark pipeline"},
                "canvas": {"supported": False, "note": "Not wired through ImgConverter's canvas pipeline"},
                "tone_map": {"supported": False, "note": "Not wired through ImgConverter's HDR tone-map pipeline"},
                "icc": {"supported": False, "note": "No ICC override or sRGB conversion in the vips fast path"},
                "avif": {"supported": _vips_format_available("avif"), "note": "Depends on the installed libvips/libheif build"},
                "jxl": {"supported": _vips_format_available("jxl"), "note": "Depends on the installed libvips/libjxl build"},
            },
            "formats": {
                fmt: _vips_format_available(fmt)
                for fmt in VIPS_OUTPUT_EXTS
            },
        },
    }
    report: dict[str, object] = {
        "schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
        "version": APP_VERSION,
        "backends": backends,
        "native_codecs": _native_codec_versions(),
        "memory": _empty_memory_sample(),
        "benchmark": None,
    }
    if benchmark_path is not None:
        report["benchmark"] = _benchmark_backends(Path(benchmark_path))
    return report


def recommend_backend(file_count: int, total_bytes: int, fmt: str,
                      preserve_metadata: bool) -> str | None:
    """Return a calm one-line advisory or None when the default is fine."""
    if file_count < 50:
        return None
    megapixels_est = total_bytes / (3 * 1024 * 1024)
    if HAS_VIPS and not preserve_metadata and fmt in ("jpeg", "png", "webp") and megapixels_est > 500:
        return (f"Tip: {file_count} files (~{megapixels_est:.0f} estimated MP). "
                f"--backend vips may be faster for large images when metadata is not needed.")
    if file_count > 500 and not HAS_EXIFTOOL:
        return (f"Tip: {file_count} files queued. ExifTool extends metadata recovery "
                f"(MakerNotes, GPS sub-IFDs, IPTC). Install from https://exiftool.org/")
    return None


def _benchmark_backends(src: Path) -> dict[str, object]:
    src = Path(src).expanduser().resolve()
    if not src.is_file():
        raise OSError(f"benchmark input is not a file: {src}")
    results: dict[str, object] = {}
    for backend in ("pillow", "vips"):
        if backend == "vips" and not HAS_VIPS:
            results[backend] = {"available": False, "status": "unavailable"}
            continue
        if backend == "vips" and not _vips_format_available("jpeg"):
            results[backend] = {"available": False, "status": "jpeg saver unavailable"}
            continue
        with tempfile.TemporaryDirectory(prefix=f"imgconverter-{backend}-bench-") as td:
            out_dir = Path(td)
            t0 = time.perf_counter()
            result = convert_file(
                src,
                out_dir,
                fmt="jpeg",
                jpeg_quality=90,
                preserve_metadata=False,
                backend=backend,
            )
            elapsed = time.perf_counter() - t0
            results[backend] = {
                "available": True,
                "status": "ok" if result.success else ("skipped" if result.skipped else "failed"),
                "elapsed_seconds": round(elapsed, 4),
                "output_bytes": result.size_after,
                "error": _redact_report_message(result.error, (src, result.dst)),
                "warnings": [
                    _redact_report_message(warning, (src, result.dst))
                    for warning in result.warnings
                ],
                "evidence": _result_performance_evidence(
                    result,
                    default_format="jpeg",
                    default_backend=backend,
                ),
            }
    return {
        "schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
        "input": _redact_history_path(src),
        "format": "jpeg",
        "quality": 90,
        "backends": results,
    }


# Plugin system — drop trusted .py files into ~/.imgconverter/plugins/ defining
# a top-level register(opts) callable. Decoder / Encoder hook signatures are
# documented in PLUGINS.md.
PLUGIN_API_VERSION = 1
PLUGIN_CAPABILITY_SCHEMA = 1
PLUGIN_TRUST_SCHEMA = 2
PLUGIN_TRUST_FILE = "trusted-plugins.json"
PLUGIN_DECODERS: dict[str, object] = {}
PLUGIN_ENCODERS: dict[str, object] = {}
PLUGIN_STORAGE: dict[str, object] = {}
PLUGIN_CAPABILITIES: dict[str, dict[str, object]] = {}
PLUGIN_CAPABILITY_KEYS = frozenset({"decoders", "encoders", "storage", "network"})
PLUGIN_REMOTE_STORAGE_SCHEMES = frozenset({
    "az", "azure", "ftp", "ftps", "gs", "gcs", "http", "https", "minio",
    "r2", "s3", "sftp", "swift", "webdav",
})


def _reset_plugin_registry():
    PLUGIN_DECODERS.clear()
    PLUGIN_ENCODERS.clear()
    PLUGIN_STORAGE.clear()
    PLUGIN_CAPABILITIES.clear()


def _as_plugin_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _normalize_plugin_capabilities(value) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("plugin capabilities must be a dict")
    unknown = sorted(set(value) - PLUGIN_CAPABILITY_KEYS)
    if unknown:
        raise ValueError(f"plugin capabilities contain unknown keys: {', '.join(unknown)}")

    normalized: dict[str, object] = {}
    for key in ("decoders", "encoders", "storage"):
        raw = value.get(key)
        if not isinstance(raw, (list, tuple, set, frozenset)):
            raise ValueError(f"plugin capabilities.{key} must be a list")
        values = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"plugin capabilities.{key} entries must be non-empty strings")
            item = item.strip().lower()
            if key == "decoders" and not item.startswith("."):
                item = f".{item}"
            if key == "storage":
                item = item.rstrip(":")
            values.append(item)
        normalized[key] = sorted(set(values))

    network = value.get("network")
    if not isinstance(network, bool):
        raise ValueError("plugin capabilities.network must be a boolean")
    normalized["network"] = network
    return normalized


def _plugin_contract_payload(payload) -> tuple[dict[str, object], bool]:
    """Return a normalized API contract and whether it is a legacy no-op."""
    if payload is None:
        return {
            "api_version": PLUGIN_API_VERSION,
            "capability_schema": PLUGIN_CAPABILITY_SCHEMA,
            "capabilities": {
                "decoders": [], "encoders": [], "storage": [], "network": False,
            },
            "legacy": True,
        }, True
    if not isinstance(payload, dict):
        raise ValueError("register() must return a dict or None")

    hook_keys = ("decoders", "encoders", "storage")
    has_hooks = any(_as_plugin_list(payload.get(key)) for key in hook_keys)
    has_contract = any(
        key in payload for key in ("api_version", "capability_schema", "capabilities")
    )
    if not has_contract and not has_hooks:
        return {
            "api_version": PLUGIN_API_VERSION,
            "capability_schema": PLUGIN_CAPABILITY_SCHEMA,
            "capabilities": {
                "decoders": [], "encoders": [], "storage": [], "network": False,
            },
            "legacy": True,
        }, True
    if "api_version" not in payload or "capabilities" not in payload:
        raise ValueError(
            "plugin API contract requires api_version and capabilities for registered hooks"
        )
    api_version = payload["api_version"]
    if isinstance(api_version, bool) or not isinstance(api_version, int):
        raise ValueError("plugin api_version must be an integer")
    if api_version != PLUGIN_API_VERSION:
        raise ValueError(
            f"unsupported plugin API version {api_version}; expected {PLUGIN_API_VERSION}"
        )
    capability_schema = payload.get("capability_schema", PLUGIN_CAPABILITY_SCHEMA)
    if isinstance(capability_schema, bool) or not isinstance(capability_schema, int):
        raise ValueError("plugin capability_schema must be an integer")
    if capability_schema != PLUGIN_CAPABILITY_SCHEMA:
        raise ValueError(
            f"unsupported plugin capability schema {capability_schema}; "
            f"expected {PLUGIN_CAPABILITY_SCHEMA}"
        )
    capabilities = _normalize_plugin_capabilities(payload["capabilities"])
    return {
        "api_version": api_version,
        "capability_schema": capability_schema,
        "capabilities": capabilities,
        "legacy": False,
    }, False


def _plugin_payload_with_module_contract(module, payload):
    """Merge declarative module constants into a register() result."""
    if payload is None:
        merged = None
    elif isinstance(payload, dict):
        merged = dict(payload)
    else:
        return payload

    module_api = getattr(module, "PLUGIN_API_VERSION", None)
    module_schema = getattr(module, "PLUGIN_CAPABILITY_SCHEMA", None)
    module_caps = getattr(module, "PLUGIN_CAPABILITIES", None)
    if module_api is not None:
        if merged is None:
            merged = {}
        if "api_version" in merged and merged["api_version"] != module_api:
            raise ValueError("plugin module API version disagrees with register()")
        merged["api_version"] = module_api
    if module_schema is not None:
        if merged is None:
            merged = {}
        if "capability_schema" in merged and merged["capability_schema"] != module_schema:
            raise ValueError("plugin module capability schema disagrees with register()")
        merged["capability_schema"] = module_schema
    if module_caps is not None:
        if merged is None:
            merged = {}
        if "capabilities" in merged:
            if _normalize_plugin_capabilities(merged["capabilities"]) != _normalize_plugin_capabilities(module_caps):
                raise ValueError("plugin module capabilities disagree with register()")
        merged["capabilities"] = module_caps
    return merged


def _register_plugin_capabilities(plugin_name: str, payload) -> dict[str, object]:
    """Validate and atomically register a plugin's declared hooks and contract."""
    contract, legacy = _plugin_contract_payload(payload)
    declared = contract["capabilities"]
    staged_decoders: dict[str, object] = {}
    staged_encoders: dict[str, object] = {}
    staged_storage: dict[str, object] = {}
    actual = {"decoders": [], "encoders": [], "storage": []}

    for decoder in _as_plugin_list(payload.get("decoders") if isinstance(payload, dict) else None):
        extensions = getattr(decoder, "extensions", None)
        open_fn = getattr(decoder, "open", None)
        if not extensions or not callable(open_fn):
            raise ValueError("decoder must expose extensions and open(src)")
        decoder_extensions = []
        for ext in extensions:
            ext = str(ext).strip().lower()
            if ext and not ext.startswith("."):
                ext = f".{ext}"
            if ext:
                decoder_extensions.append(ext)
                staged_decoders[ext] = decoder
        if not decoder_extensions:
            raise ValueError("decoder must expose at least one non-empty extension")
        actual["decoders"].extend(decoder_extensions)

    for encoder in _as_plugin_list(payload.get("encoders") if isinstance(payload, dict) else None):
        fmt = str(getattr(encoder, "fmt", "")).strip().lower()
        extension = str(getattr(encoder, "extension", "")).strip().lower()
        save_fn = getattr(encoder, "save", None)
        if not fmt or not extension or not callable(save_fn):
            raise ValueError("encoder must expose fmt, extension, and save(img, path, options)")
        if not extension.startswith("."):
            extension = f".{extension}"
        setattr(encoder, "extension", extension)
        staged_encoders[fmt] = encoder
        actual["encoders"].append(fmt)

    for storage in _as_plugin_list(payload.get("storage") if isinstance(payload, dict) else None):
        scheme = str(getattr(storage, "scheme", "")).strip().lower().rstrip(":")
        write_fn = getattr(storage, "write", None)
        if not scheme or not callable(write_fn):
            raise ValueError("storage must expose scheme and write(src, dst_uri)")
        staged_storage[scheme] = storage
        actual["storage"].append(scheme)

    actual = {key: sorted(set(values)) for key, values in actual.items()}
    for key in ("decoders", "encoders", "storage"):
        if actual[key] != declared[key]:
            raise ValueError(
                f"plugin capabilities.{key} does not match registered {key}"
            )
    if any(scheme in PLUGIN_REMOTE_STORAGE_SCHEMES for scheme in actual["storage"]):
        if declared["network"] is not True:
            raise ValueError("remote storage capabilities require network=true")

    summary = {
        "api_version": contract["api_version"],
        "capability_schema": contract["capability_schema"],
        "contract": "legacy" if legacy else "v1",
        "capabilities": declared,
        **actual,
    }
    # No global registry is changed until the complete declaration and all
    # hooks have passed validation.
    PLUGIN_DECODERS.update(staged_decoders)
    PLUGIN_ENCODERS.update(staged_encoders)
    PLUGIN_STORAGE.update(staged_storage)
    PLUGIN_CAPABILITIES[plugin_name] = summary
    return summary


def get_plugin_capability_summary() -> str:
    parts = []
    if PLUGIN_DECODERS:
        parts.append("Plugin decoders " + ", ".join(sorted(PLUGIN_DECODERS)))
    if PLUGIN_ENCODERS:
        parts.append("Plugin encoders " + ", ".join(sorted(PLUGIN_ENCODERS)))
    if PLUGIN_STORAGE:
        parts.append("Plugin storage " + ", ".join(f"{s}://" for s in sorted(PLUGIN_STORAGE)))
    network_plugins = sorted(
        name for name, summary in PLUGIN_CAPABILITIES.items()
        if isinstance(summary.get("capabilities"), dict)
        and summary["capabilities"].get("network") is True
    )
    if network_plugins:
        parts.append("Plugin network access " + ", ".join(network_plugins))
    return "; ".join(parts)


def _plugin_dir() -> Path:
    return Path.home() / ".imgconverter" / "plugins"


def _plugin_trust_path() -> Path:
    return _plugin_dir() / PLUGIN_TRUST_FILE


def _load_plugin_trust() -> dict[str, dict]:
    path = _plugin_trust_path()
    data, status, _schema = _read_persisted_json(
        path,
        "plugin trust",
        PLUGIN_TRUST_SCHEMA,
        schema_keys=("schema_version", "schema"),
    )
    if status in {"missing", "unsupported", "corrupt", "unreadable"}:
        return {}
    if not isinstance(data, dict):
        return {}
    records = data.get("plugins", {}) if isinstance(data, dict) else {}
    if not isinstance(records, dict):
        _quarantine_persisted_state(path, "plugin trust")
        return {}
    cleaned = {
        str(name): record
        for name, record in records.items()
        if isinstance(record, dict)
    }
    if status == "legacy":
        try:
            _write_plugin_trust(cleaned)
        except OSError:
            _diag_log("plugin trust migration write failed", level="WARNING")
    return cleaned


def _write_plugin_trust(records: dict[str, dict]) -> None:
    path = _plugin_trust_path()
    newer = _newer_state_on_disk(path, PLUGIN_TRUST_SCHEMA, ("schema_version", "schema"))
    if newer is not None:
        raise OSError(f"plugin trust was saved by a newer version (format {newer}); left unchanged")
    payload = {
        "schema_version": PLUGIN_TRUST_SCHEMA,
        "plugins": dict(sorted(records.items())),
    }
    _write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _resolve_plugin_ref(ref: str | Path) -> Path:
    plugin_dir = _plugin_dir()
    raw = Path(ref).expanduser()
    candidate = raw if raw.is_absolute() or raw.parent != Path(".") else plugin_dir / raw
    if candidate.suffix.lower() != ".py":
        raise ValueError("plugin must be a .py file")
    if candidate.name.startswith("_"):
        raise ValueError("helper plugins beginning with '_' are not executable entry points")
    if candidate.is_symlink():
        raise ValueError("symlinked plugin files are not supported")
    if not candidate.is_file():
        raise ValueError(f"plugin not found: {candidate}")
    try:
        if candidate.parent.resolve() != plugin_dir.resolve():
            raise ValueError(f"plugin must live in {plugin_dir}")
    except OSError as e:
        raise ValueError(f"plugin path cannot be resolved: {e}") from e
    return candidate


def _plugin_name_from_ref(ref: str | Path) -> str:
    if str(ref).startswith("ep:"):
        return str(ref)
    name = Path(ref).name
    if Path(name).suffix == "":
        name += ".py"
    return name


def _plugin_contract_inventory(py: Path, record: dict | None = None) -> dict[str, object]:
    """Inspect declarative plugin metadata without importing or executing it."""
    import ast

    inventory: dict[str, object] = {
        "api_version": None,
        "capability_schema": None,
        "capabilities": {},
        "contract_status": "not available before import",
    }
    record = record if isinstance(record, dict) else {}
    if "api_version" in record:
        inventory["api_version"] = record.get("api_version")
    if "capability_schema" in record:
        inventory["capability_schema"] = record.get("capability_schema")
    if "capabilities" in record:
        try:
            inventory["capabilities"] = _normalize_plugin_capabilities(record["capabilities"])
            inventory["contract_status"] = "manifest"
        except ValueError:
            inventory["contract_status"] = "invalid"

    try:
        source = py.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py))
    except (OSError, UnicodeError, SyntaxError) as exc:
        inventory["contract_status"] = "invalid"
        inventory["contract_error"] = f"cannot inspect declarations: {exc}"
        return inventory

    values = {}
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if not isinstance(target, ast.Name) or target.id not in {
                "PLUGIN_API_VERSION", "PLUGIN_CAPABILITY_SCHEMA", "PLUGIN_CAPABILITIES",
            }:
                continue
            try:
                values[target.id] = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError):
                inventory["contract_status"] = "invalid"
                inventory["contract_error"] = f"{target.id} must be a literal declaration"
                return inventory

    if not values:
        return inventory
    if "PLUGIN_API_VERSION" not in values or "PLUGIN_CAPABILITIES" not in values:
        inventory["contract_status"] = "invalid"
        inventory["contract_error"] = (
            "PLUGIN_API_VERSION and PLUGIN_CAPABILITIES must be declared together"
        )
        return inventory
    api_version = values["PLUGIN_API_VERSION"]
    capability_schema = values.get("PLUGIN_CAPABILITY_SCHEMA", PLUGIN_CAPABILITY_SCHEMA)
    try:
        if isinstance(api_version, bool) or not isinstance(api_version, int):
            raise ValueError("PLUGIN_API_VERSION must be an integer")
        if api_version != PLUGIN_API_VERSION:
            raise ValueError(
                f"unsupported plugin API version {api_version}; expected {PLUGIN_API_VERSION}"
            )
        if isinstance(capability_schema, bool) or not isinstance(capability_schema, int):
            raise ValueError("PLUGIN_CAPABILITY_SCHEMA must be an integer")
        if capability_schema != PLUGIN_CAPABILITY_SCHEMA:
            raise ValueError(
                f"unsupported plugin capability schema {capability_schema}; "
                f"expected {PLUGIN_CAPABILITY_SCHEMA}"
            )
        capabilities = _normalize_plugin_capabilities(values["PLUGIN_CAPABILITIES"])
    except ValueError as exc:
        inventory["contract_status"] = "invalid"
        inventory["contract_error"] = str(exc)
        return inventory
    inventory.update({
        "api_version": api_version,
        "capability_schema": capability_schema,
        "capabilities": capabilities,
        "contract_status": "declared",
    })
    inventory.pop("contract_error", None)
    return inventory


def _plugin_trust_status(
    py: Path,
    records: dict[str, dict],
    *,
    digest: str | None = None,
) -> tuple[str, str]:
    if py.name.startswith("_"):
        return "skipped", "helper module"
    if py.suffix.lower() != ".py":
        return "skipped", "not a Python plugin"
    if py.is_symlink():
        return "blocked", "symlinked plugin files are not loaded"
    if not py.is_file():
        return "blocked", "not a regular file"
    if digest is None:
        try:
            digest = _file_sha256(py)
        except OSError as e:
            return "blocked", str(e)
    record = records.get(py.name)
    if not record:
        return "untrusted", f"run --trust-plugin {py.name} after auditing it"
    if record.get("sha256") != digest:
        return "changed", f"content hash changed; re-audit and run --trust-plugin {py.name}"
    return "trusted", digest


def _entrypoint_module_name(value: str) -> str:
    return str(value).split(":", 1)[0].split("[", 1)[0].strip()


def _entrypoint_distribution_digest(ep) -> str:
    """Stable digest for the package files that can affect an entry-point plugin."""
    dist = getattr(ep, "dist", None)
    if dist:
        try:
            direct_url = dist.read_text("direct_url.json")
        except (AttributeError, OSError, TypeError):
            direct_url = None
        if direct_url:
            try:
                direct_info = json.loads(direct_url)
            except (TypeError, json.JSONDecodeError):
                direct_info = {}
            if isinstance(direct_info, dict) and isinstance(direct_info.get("dir_info"), dict):
                if direct_info["dir_info"].get("editable") is True:
                    return ""
    files = list(getattr(dist, "files", None) or []) if dist else []
    module_name = _entrypoint_module_name(getattr(ep, "value", ""))
    if not dist or not files or not module_name:
        return ""

    module_path = module_name.replace(".", "/")
    root_name = module_name.split(".", 1)[0]
    selected = []
    for file_ref in files:
        rel = str(file_ref).replace("\\", "/")
        lower = rel.lower()
        if "__pycache__" in lower or lower.endswith((".pyc", ".pyo")):
            continue
        filename = rel.rsplit("/", 1)[-1]
        is_module_file = (
            rel == f"{module_path}.py"
            or rel.startswith(f"{module_path}/")
            or rel == f"{root_name}.py"
            or rel.startswith(f"{root_name}/")
        )
        is_record_file = ".dist-info/" in rel and filename in {
            "RECORD",
            "METADATA",
            "entry_points.txt",
        }
        if is_module_file or is_record_file:
            selected.append(file_ref)

    if not selected:
        selected = [
            file_ref for file_ref in files
            if str(file_ref).replace("\\", "/").lower().endswith(".py")
            and "__pycache__" not in str(file_ref).replace("\\", "/").lower()
        ]
    if not selected:
        return ""

    import hashlib
    h = hashlib.sha256()
    for file_ref in sorted(selected, key=lambda p: str(p).replace("\\", "/")):
        rel = str(file_ref).replace("\\", "/")
        h.update(rel.encode("utf-8", "replace"))
        h.update(b"\0")
        try:
            located = Path(dist.locate_file(file_ref))
            if located.is_file():
                digest = _file_sha256(located)
                size = located.stat().st_size
            else:
                file_hash = getattr(file_ref, "hash", None)
                digest = str(file_hash.value) if file_hash else "missing"
                size = getattr(file_ref, "size", "") or ""
        except OSError:
            digest = "unreadable"
            size = ""
        h.update(str(digest).encode("utf-8", "replace"))
        h.update(b"\0")
        h.update(str(size).encode("ascii", "replace"))
        h.update(b"\n")
    return h.hexdigest()


def _trust_plugin(ref: str | Path) -> tuple[bool, str]:
    ref_str = str(ref)
    if ref_str.startswith("ep:"):
        records = _load_plugin_trust()
        for ep_info in _discover_entrypoint_plugins():
            if ep_info["trust_key"] == ref_str:
                digest = ep_info.get("sha256", "")
                if not digest:
                    return False, f"[plugins] trust failed: no package digest for {ep_info['name']}"
                records[ref_str] = {
                    "package": ep_info["package"],
                    "version": ep_info["version"],
                    "module": ep_info["module"],
                    "sha256": digest,
                    "trusted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                for key in ("api_version", "capability_schema", "capabilities"):
                    if key in ep_info:
                        records[ref_str][key] = ep_info[key]
                _write_plugin_trust(records)
                return True, (
                    f"[plugins] trusted entry-point {ep_info['name']} "
                    f"({ep_info['package']}=={ep_info['version']} {digest[:12]})"
                )
        return False, f"[plugins] no entry-point found matching {ref_str}"
    try:
        py = _resolve_plugin_ref(ref)
        digest = _file_sha256(py)
        records = _load_plugin_trust()
        record = {
            "sha256": digest,
            "trusted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "path": str(py),
        }
        contract = _plugin_contract_inventory(py)
        for key in ("api_version", "capability_schema", "capabilities"):
            if contract.get(key) not in (None, {}):
                record[key] = contract[key]
        records[py.name] = record
        _write_plugin_trust(records)
        return True, f"[plugins] trusted {py.name} ({digest[:12]})"
    except (OSError, ValueError) as e:
        return False, f"[plugins] trust failed: {e}"


def _untrust_plugin(ref: str | Path) -> tuple[bool, str]:
    name = _plugin_name_from_ref(ref)
    records = _load_plugin_trust()
    if name not in records:
        return False, f"[plugins] no trusted entry for {name}"
    del records[name]
    _write_plugin_trust(records)
    return True, f"[plugins] removed trust for {name}"


def _list_plugins() -> int:
    plugin_dir = _plugin_dir()
    records = _load_plugin_trust()
    print(f"[plugins] directory: {plugin_dir}")
    if plugin_dir.is_dir():
        seen = set()
        for py in sorted(plugin_dir.glob("*.py")):
            seen.add(py.name)
            status, detail = _plugin_trust_status(py, records)
            suffix = detail[:12] if status == "trusted" else detail
            print(f"[plugins] {py.name}: {status} ({suffix})")
        for name in sorted(set(records) - seen):
            if not name.startswith("ep:"):
                print(f"[plugins] {name}: missing trusted entry")
    else:
        print("[plugins] no plugin directory")

    ep_plugins = _discover_entrypoint_plugins()
    if ep_plugins:
        print(f"\n[plugins] entry-points ({len(ep_plugins)} discovered):")
        for ep_info in ep_plugins:
            status, detail = _entrypoint_trust_status(ep_info, records)
            print(f"[plugins]   {ep_info['name']}: {status} ({ep_info['package']}=={ep_info['version']})")
            print(f"[plugins]     module: {ep_info['module']}")
            if status == "untrusted":
                print(f"[plugins]     trust with: --trust-plugin {ep_info['trust_key']}")
    return EXIT_OK


def get_plugin_trust_rows() -> list[dict]:
    """Return plugin trust inventory without importing or executing plugins."""
    plugin_dir = _plugin_dir()
    records = _load_plugin_trust()
    rows: list[dict] = []
    seen = set()
    if plugin_dir.is_dir():
        for py in sorted(plugin_dir.glob("*.py")):
            seen.add(py.name)
            status, detail = _plugin_trust_status(py, records)
            digest = ""
            if py.is_file() and not py.is_symlink():
                try:
                    digest = _file_sha256(py)
                except OSError:
                    digest = ""
            row = {
                "name": py.name,
                "path": str(py),
                "trust_ref": str(py),
                "status": status,
                "hash_prefix": digest[:12],
                "sha256": digest,
                "reason": "trusted file matches manifest" if status == "trusted" else detail,
            }
            row.update(_plugin_contract_inventory(py, records.get(py.name)))
            rows.append(row)
    for name in sorted(set(records) - seen):
        if name.startswith("ep:"):
            continue
        row = {
            "name": name,
            "path": str(plugin_dir / name),
            "trust_ref": name,
            "status": "missing",
            "hash_prefix": str(records[name].get("sha256", ""))[:12],
            "sha256": str(records[name].get("sha256", "")),
            "reason": "trusted manifest entry has no file on disk",
        }
        row.update(_plugin_contract_inventory(plugin_dir / name, records.get(name)))
        rows.append(row)

    for ep_info in _discover_entrypoint_plugins():
        status, detail = _entrypoint_trust_status(ep_info, records)
        row = {
            "name": ep_info["trust_key"],
            "path": ep_info["module"],
            "trust_ref": ep_info["trust_key"],
            "status": status,
            "hash_prefix": str(ep_info.get("sha256", ""))[:12],
            "sha256": str(ep_info.get("sha256", "")),
            "reason": detail,
        }
        row.update({
            "api_version": ep_info.get("api_version"),
            "capability_schema": ep_info.get("capability_schema"),
            "capabilities": ep_info.get("capabilities", {}),
            "contract_status": (
                "declared" if ep_info.get("capabilities") is not None
                else "not available before import"
            ),
        })
        rows.append(row)
    return rows


def _discover_entrypoint_plugins() -> list[dict]:
    """Discover packages advertising ``imgconverter.plugins`` entry points."""
    results: list[dict] = []
    try:
        from importlib.metadata import entry_points
        for ep in entry_points(group="imgconverter.plugins"):
            pkg = ep.dist.name if ep.dist else "unknown"
            ver = ep.dist.version if ep.dist else "0"
            results.append({
                "name": ep.name,
                "package": pkg,
                "version": ver,
                "module": ep.value,
                "trust_key": f"ep:{pkg}=={ver}:{ep.name}",
                "sha256": _entrypoint_distribution_digest(ep),
            })
    except Exception as exc:
        _diag_log(f"entry-point discovery failed: {exc}", level="WARNING")
    return results


def _entrypoint_trust_status(ep_info: dict, records: dict[str, dict]) -> tuple[str, str]:
    key = ep_info["trust_key"]
    record = records.get(key)
    if not record:
        return "untrusted", f"run --trust-plugin {key} to trust this package plugin"
    if record.get("version") != ep_info["version"]:
        return "changed", f"package updated from {record.get('version')} to {ep_info['version']}"
    current_digest = str(ep_info.get("sha256", ""))
    trusted_digest = str(record.get("sha256", ""))
    if not current_digest:
        return "changed", "package digest unavailable; re-audit before loading"
    if trusted_digest != current_digest:
        return "changed", "package content hash changed; re-audit before loading"
    return "trusted", f"{ep_info['package']}=={ep_info['version']} {current_digest[:12]}"


def _load_plugins() -> list[str]:
    """Discover and import trusted user + entry-point plugins."""
    _reset_plugin_registry()
    trust_records = _load_plugin_trust()
    loaded = []

    plugin_dir = _plugin_dir()
    if plugin_dir.is_dir():
        for py in sorted(plugin_dir.glob("*.py")):
            try:
                source_bytes = py.read_bytes()
            except OSError as exc:
                print(f"[plugins] skipped {py.name}: {exc}", file=sys.stderr)
                continue
            import hashlib
            source_digest = hashlib.sha256(source_bytes).hexdigest()
            status, detail = _plugin_trust_status(
                py, trust_records, digest=source_digest,
            )
            if status != "trusted":
                print(f"[plugins] skipped {py.name}: {detail}", file=sys.stderr)
                continue
            try:
                mod_name = f"imgconverter_plugin_{py.stem}"
                spec = importlib.util.spec_from_file_location(mod_name, py)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    code = compile(source_bytes, str(py), "exec")
                    exec(code, mod.__dict__)
                    register_fn = getattr(mod, "register", None)
                    if not callable(register_fn):
                        raise ValueError("plugin must expose callable register(opts)")
                    capabilities = register_fn({
                        "app_version": APP_VERSION,
                        "plugin_api_version": PLUGIN_API_VERSION,
                        "capability_schema": PLUGIN_CAPABILITY_SCHEMA,
                    })
                    capabilities = _plugin_payload_with_module_contract(mod, capabilities)
                    registered = _register_plugin_capabilities(py.stem, capabilities)
                    details = []
                    if registered.get("decoders"):
                        details.append("decoders=" + ",".join(registered["decoders"]))
                    if registered.get("encoders"):
                        details.append("encoders=" + ",".join(registered["encoders"]))
                    if registered.get("storage"):
                        details.append("storage=" + ",".join(registered["storage"]))
                    if registered.get("capabilities", {}).get("network"):
                        details.append("network=true")
                    if details:
                        print(f"[plugins] {py.name}: registered {'; '.join(details)}")
                    loaded.append(py.stem)
            except Exception as e:
                print(f"[plugins] failed to load {py.name}: {e}", file=sys.stderr)

    for ep_info in _discover_entrypoint_plugins():
        status, detail = _entrypoint_trust_status(ep_info, trust_records)
        if status != "trusted":
            continue
        try:
            parts = ep_info["module"].rsplit(":", 1)
            mod = importlib.import_module(parts[0])
            if len(parts) == 2:
                register_fn = getattr(mod, parts[1])
            else:
                register_fn = getattr(mod, "register", None)
            if callable(register_fn):
                capabilities = register_fn({
                    "app_version": APP_VERSION,
                    "plugin_api_version": PLUGIN_API_VERSION,
                    "capability_schema": PLUGIN_CAPABILITY_SCHEMA,
                })
                capabilities = _plugin_payload_with_module_contract(mod, capabilities)
                _register_plugin_capabilities(ep_info["name"], capabilities)
            else:
                raise ValueError("entry-point plugin must expose callable register(opts)")
            loaded.append(ep_info["name"])
            print(f"[plugins] entry-point: loaded {ep_info['name']} ({ep_info['package']})")
        except Exception as e:
            print(f"[plugins] entry-point {ep_info['name']} failed: {e}", file=sys.stderr)

    return loaded

# Optional: jpegoptim / jpegtran for lossless JPEG recompression — bit-preserving
# size reduction without re-encoding pixels. Either is sufficient.
JPEGOPTIM_PATH = shutil.which("jpegoptim")
JPEGTRAN_PATH = shutil.which("jpegtran")
PNGQUANT_PATH = shutil.which("pngquant")
HAS_JPEG_RECOMPRESS = JPEGOPTIM_PATH is not None or JPEGTRAN_PATH is not None


# After a scan: 0xFF followed by anything but a stuffed zero, a restart or fill.
JPEG_NEXT_MARKER = re.compile(rb"\xff(?=[^\x00\xff\xd0-\xd7])")


def _jpeg_segments(data: bytes):
    """Yield (marker, start, end) for the first picture in a JPEG file.

    A scan includes its compressed data. The last item is the end marker, so
    anything after its end is something else: a video, a gain map, more views.
    """
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG file")
    position = 2
    while True:
        while data[position:position + 2] == b"\xff\xff":
            position += 1
        if data[position:position + 1] != b"\xff" or position + 2 > len(data):
            raise ValueError("damaged JPEG structure")
        marker = data[position + 1]
        if marker == 0xD9:
            yield marker, position, position + 2
            return
        if position + 4 > len(data):
            raise ValueError("damaged JPEG structure")
        (length,) = struct.unpack_from(">H", data, position + 2)
        end = position + 2 + length
        if length < 2 or end > len(data):
            raise ValueError("damaged JPEG structure")
        if marker == 0xDA:
            # Compressed data runs to the next real marker.
            following = JPEG_NEXT_MARKER.search(data, end)
            if following is None:
                raise ValueError("JPEG ends too early")
            end = following.start()
        yield marker, position, end
        position = end


def _end_jpeg(data: bytes) -> bytes:
    """Add the end marker some programs leave out. The pixels are all there."""
    try:
        for _segment in _jpeg_segments(data):
            pass
    except ValueError:
        # Zeros at the end may be padding or picture, so they stay.
        data += b"\xff\xd9"
        for _segment in _jpeg_segments(data):
            pass
    return data


def _mpf_index(data: bytes) -> tuple[int, str, list[int]] | None:
    """Find the index of a JPEG with extra pictures behind the first one.

    Returns where its offsets count from, its byte order, and where the entry
    of each picture is. Size and offset are 4 and 8 bytes into an entry.
    """
    for marker, start, end in _jpeg_segments(data):
        if marker != 0xE2 or data[start + 4:start + 8] != b"MPF\0":
            continue
        base = start + 8
        try:
            order = {b"II": "<", b"MM": ">"}[data[base:base + 2]]
            (directory,) = struct.unpack_from(order + "I", data, base + 4)
            (count,) = struct.unpack_from(order + "H", data, base + directory)
            for index in range(count):
                tag, _kind, length, value = struct.unpack_from(
                    order + "HHII", data, base + directory + 2 + 12 * index)
                if tag == 0xB002 and base + value + length <= end:
                    return base, order, [base + value + 16 * n for n in range(length // 16)]
        except (KeyError, struct.error):
            pass
        raise ValueError("the index of the extra pictures is damaged")
    return None


def _rejoin_jpeg(original: bytes, optimized: bytes) -> bytes:
    """Combine the picture of ``optimized`` with everything else in ``original``.

    Recompressors drop whatever follows the picture and some of what precedes
    it. Motion photo videos and Samsung's extras are found from the end of the
    file, so they work as they are. The index of extra pictures counts from the
    start and has to be moved along.
    """
    before = list(_jpeg_segments(original))
    after = list(_jpeg_segments(optimized))

    def is_extra(marker: int) -> bool:
        return 0xE0 <= marker <= 0xEF or marker == 0xFE

    old_end = before[-1][2]
    data = bytearray(b"\xff\xd8")
    data += b"".join(original[start:end] for marker, start, end in before if is_extra(marker))
    data += b"".join(optimized[start:end] for marker, start, end in after if not is_extra(marker))
    moved = len(data) - old_end
    data += original[old_end:]
    if old := _mpf_index(original):
        old_base, order, old_entries = old
        new_base, _order, new_entries = _mpf_index(bytes(data))
        for number, (old_entry, new_entry) in enumerate(zip(old_entries, new_entries)):
            size, offset = struct.unpack_from(order + "II", original, old_entry + 4)
            if number == 0:
                size += moved
            elif offset:
                offset += moved + old_base - new_base
            struct.pack_into(order + "II", data, new_entry + 4, size, offset)
    return bytes(data)


def _recompress_jpeg_lossless(
    src: Path, dst: Path, strip_metadata: bool,
    strip_fields: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """Run a pixel-preserving JPEG recompressor and publish only on success."""
    if not (JPEGOPTIM_PATH or JPEGTRAN_PATH):
        return False, "no jpegoptim or jpegtran on PATH"
    groups = frozenset({"all"}) if strip_metadata else strip_fields
    work_path = _new_temp_output(dst.parent, dst.suffix)
    optimized = None
    try:
        original = _end_jpeg(src.read_bytes())
        if groups:
            original = _strip_jpeg_segments(original, groups)
        work_path.write_bytes(original)

        # Bare names plus a working folder: these tools can't read Unicode paths.
        if JPEGOPTIM_PATH:
            tool, finished = "jpegoptim", work_path
            command = [JPEGOPTIM_PATH, "--overwrite", "--quiet", work_path.name]
        else:
            tool = "jpegtran"
            optimized = finished = _new_temp_output(dst.parent, f".jpegtran{dst.suffix}")
            command = [JPEGTRAN_PATH, "-copy", "all", "-optimize",
                       "-outfile", optimized.name, work_path.name]
        try:
            proc = _run_tool(command, timeout=60, cwd=dst.parent)
        except subprocess.TimeoutExpired:
            return False, f"{tool} timed out"
        if proc.returncode != 0:
            return False, (proc.stderr or f"{tool} failed").strip()
        finished.write_bytes(_rejoin_jpeg(original, finished.read_bytes()))
        os.replace(finished, dst)
        return True, tool
    except (OSError, ValueError) as e:
        return False, f"recompress failed: {e}"
    finally:
        work_path.unlink(missing_ok=True)
        if optimized is not None:
            optimized.unlink(missing_ok=True)


# ── Metadata Operations (Part 1/2: stripping + ExifTool) ─────────────────────
# Part 2 (presence detection, report finalization, sidecar ingestion) is below
# the format-family definitions near METADATA_KINDS.

STRIP_PRESETS = {
    "none":       frozenset(),
    "all":        frozenset({"all"}),
    "gps":        frozenset({"gps"}),
    "gps+device": frozenset({"gps", "device"}),
}

GPS_EXIF_TAGS = {
    0x0001, 0x0002, 0x0003, 0x0004, 0x0005, 0x0006, 0x0007,
    0x0008, 0x0009, 0x000A, 0x000B, 0x000C, 0x000D, 0x000E,
    0x000F, 0x0010, 0x0011, 0x0012, 0x001B, 0x001C, 0x001D, 0x001E,
}
DEVICE_EXIF_TAGS = {
    0x010F,  # Make
    0x0110,  # Model
    0x0131,  # Software
    0x013C,  # HostComputer
    0x927C,  # MakerNote (serial numbers, owner, unreadable without Make anyway)
    0x9999,  # Xiaomi settings
    0x9A00,  # Xiaomi model
    0xA430,  # CameraOwnerName
    0xA431,  # BodySerialNumber
    0xA432,  # LensSpecification
    0xA433,  # LensMake
    0xA434,  # LensModel
    0xA435,  # LensSerialNumber
    0xA439,  # CameraFirmware
    0xA43A,  # RAWDevelopingSoftware
    0xA43B,  # ImageEditingSoftware
    0xA43C,  # MetadataEditingSoftware
    0xC614,  # UniqueCameraModel (DNG)
    0xC615,  # LocalizedCameraModel (DNG)
    0xC62F,  # CameraSerialNumber (DNG)
    0xC7A1,  # CameraLabel (DNG)
}
# These write place names from their built-in map into the maker notes.
MAKER_NOTES_WITH_PLACES = ("panasonic", "leica", "ricoh", "samsung")
# Whole metadata blocks that TIFF files keep as tags: XMP, IPTC, Photoshop, ICC.
EMBEDDED_BLOCK_TAGS = {0x02BC, 0x83BB, 0x8649, 0x8773}
# Tags that describe how a TIFF stores its pixels, meaningless in another file.
TIFF_LAYOUT_TAGS = {
    254, 255, 256, 257, 258, 259, 262, 266, 273, 277, 278, 279, 284, 288, 289,
    292, 293, 297, 301, 317, 318, 319, 320, 322, 323, 324, 325, 330, 332, 334,
    336, 338, 339, 340, 341, 347, 512, 513, 514, 515, 517, 518, 519, 520, 521,
    529, 530, 531, 532,
}
# XMP property names, whatever their namespace prefix.
XMP_STRIP = {
    "gps": re.compile(
        r"gps|latitude|longt?itude|altitude|^lrftarget"
        r"|^(city|state|provincestate|country|countrycode|countryname|worldregion|sublocation"
        r"|location|locationcreated|locationshown|locationname|locationid|shotlocation)$", re.I),
    "device": re.compile(
        r"serialnumber|firmware|^lens|software$|^(softwareagent|creatortool|hostcomputer)$"
        r"|^(unique|localized)?(camera|drone|device|flash)?"
        r"(make|manufacturer|model|modelname|ownername)$"
        r"|^(cameralabel|cameraprofile|productname)$", re.I),
    # What the file held besides the picture. An output only has the picture.
    "container": re.compile(r"^(motionphoto|microvideo)", re.I),
}
XMP_STRIP_NAMESPACES = {
    "gps": {"http://www.w3.org/2003/01/geo/wgs84_pos#", "http://www.georss.org/georss"},
    "container": {
        "http://ns.google.com/photos/1.0/container/", "http://ns.adobe.com/hdr-gain-map/1.0/",
    },
}
XMP_CONTAINER = re.compile(
    rb"MotionPhoto|MicroVideo|ns\.google\.com/photos/1\.0/container/|hdr-gain-map/1\.0/")
XMP_ORIENTATION = re.compile(
    rb"""\s+tiff:Orientation\s*=\s*("[^"]*"|'[^']*')|<tiff:Orientation>[^<]*</tiff:Orientation>""")
# What an encoder may still read from the image itself. Pillow falls back to
# img.info for comments, profiles and EXIF, which put stripped data back.
KEPT_IMAGE_INFO = ("transparency", "background", "duration", "loop", "default_image")


def _nikon_note_has_place(data: bytes) -> bool:
    """True when a Nikon maker note holds a country or place name."""
    start = data.find(b"Nikon\0\x02")
    if start < 0:
        return False
    base = start + 10
    order = {b"II": "<", b"MM": ">"}.get(data[base:base + 2])
    if order is None:
        return False
    try:
        (first,) = struct.unpack_from(order + "I", data, base + 4)
        (count,) = struct.unpack_from(order + "H", data, base + first)
        for index in range(count):
            tag, _kind, length, value = struct.unpack_from(
                order + "HHII", data, base + first + 2 + 12 * index)
            if tag == 0x39:  # text encoding, country code, level, name
                place = data[base + value:base + value + length]
                return bool((place[1:4] + place[5:]).strip(b"\0 "))
    except struct.error:
        pass
    return False


def _maker_note_has_place(src: Path) -> bool:
    try:
        with _open_picture(src) as img:
            make = str(img.getexif().get(0x010F, "")).strip().lower()
        if make.startswith(MAKER_NOTES_WITH_PLACES):
            return True
    except Exception:
        pass  # a camera RAW file, for one
    with open(src, "rb") as fp:
        return _nikon_note_has_place(fp.read(16 << 20))


def _strip_exif_fields(exif_bytes: bytes, groups: frozenset[str]) -> bytes | None:
    """Remove selected tag groups, or return None when parsing fails."""
    if not exif_bytes or not groups or "all" in groups:
        return exif_bytes
    try:
        exif = Image.Exif()
        exif.load(exif_bytes)
        unwanted = set(EMBEDDED_BLOCK_TAGS)
        if "gps" in groups:
            unwanted.add(0x8825)
            if (str(exif.get(0x010F, "")).strip().lower().startswith(MAKER_NOTES_WITH_PLACES)
                    or _nikon_note_has_place(exif_bytes)):
                unwanted.add(0x927C)
        if "device" in groups:
            unwanted |= DEVICE_EXIF_TAGS
        # Remove the GPS pointer before anything reads that block: Pillow writes
        # back every nested block it has already loaded.
        for tag in unwanted:
            if tag in exif:
                del exif[tag]
        # Serial numbers, lens and owner live one level down.
        details = exif.get_ifd(0x8769)
        for tag in unwanted:
            details.pop(tag, None)
        return exif.tobytes()
    except Exception:
        # Never pass malformed EXIF through after the caller requested a
        # selective privacy edit.  Omitting EXIF is safer than leaking GPS or
        # device identifiers while claiming that they were removed.
        return None


def _exif_from_image(img: Image.Image) -> bytes | None:
    """The image's EXIF block. TIFF keeps these values as its own tags instead."""
    if stored := img.info.get("exif"):
        return stored
    try:
        exif = img.getexif()
        for tag in TIFF_LAYOUT_TAGS | EMBEDDED_BLOCK_TAGS:
            if tag in exif:
                del exif[tag]
        return exif.tobytes() if len(exif) else None
    except Exception:
        return None


def _refresh_exif(exif_bytes: bytes) -> bytes:
    """Match EXIF to the finished pixels: upright, and without the old thumbnail.

    Edits in place instead of rebuilding, so camera maker notes keep the offsets
    they rely on.
    """
    data = bytearray(exif_bytes)
    base = 6 if data[:6] == b"Exif\0\0" else 0
    order = {b"II": "<", b"MM": ">"}.get(bytes(data[base:base + 2]))
    if order is None:
        return exif_bytes
    try:
        (first,) = struct.unpack_from(order + "I", data, base + 4)
        (count,) = struct.unpack_from(order + "H", data, base + first)
        for index in range(count):
            entry = base + first + 2 + 12 * index
            if struct.unpack_from(order + "H", data, entry)[0] == 0x0112:
                struct.pack_into(order + "HH", data, entry + 8, 1, 0)
        link = base + first + 2 + 12 * count
        (second,) = struct.unpack_from(order + "I", data, link)
        if not second:
            return bytes(data)
        (count,) = struct.unpack_from(order + "H", data, base + second)
        found = {}
        for index in range(count):
            entry = base + second + 2 + 12 * index
            tag, kind, _length = struct.unpack_from(order + "HHI", data, entry)
            found[tag] = struct.unpack_from(order + ("H" if kind == 3 else "I"), data, entry + 8)[0]
        struct.pack_into(order + "I", data, link, 0)
        start, size = found.get(0x0201), found.get(0x0202)
        if start and size and base + start + size <= len(data):
            data[base + start:base + start + size] = bytes(size)
    except struct.error:
        return exif_bytes
    return bytes(data)


def _strip_xmp_fields(xmp: bytes, groups: frozenset[str]) -> bytes | None:
    """Remove the named groups from an XMP packet, or return None when it can't be read."""
    from xml.dom import minidom

    rules = [XMP_STRIP[group] for group in groups if group in XMP_STRIP]
    namespaces = set().union(*(XMP_STRIP_NAMESPACES.get(group, ()) for group in groups))
    if b"<!DOCTYPE" in xmp or b"<!ENTITY" in xmp:
        return None
    try:
        root = minidom.parseString(xmp.strip(b"\0 \t\r\n")).documentElement
    except Exception:
        return None

    def unwanted(node) -> bool:
        if node.namespaceURI in namespaces:
            return True
        return any(rule.search(node.localName or "") for rule in rules)

    pending = [root]
    while pending:
        element = pending.pop()
        for index in reversed(range(element.attributes.length)):
            attribute = element.attributes.item(index)
            if attribute.prefix != "xmlns" and unwanted(attribute):
                element.removeAttributeNode(attribute)
        for child in list(element.childNodes):
            if child.nodeType != child.ELEMENT_NODE:
                continue
            if unwanted(child):
                element.removeChild(child)
            else:
                pending.append(child)
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        + root.toxml() + '<?xpacket end="w"?>'
    ).encode("utf-8")


def _strip_iptc_records(data: bytes, groups: frozenset[str]) -> bytes:
    """Remove the named groups from an IPTC block. Raises ValueError when it's damaged."""
    unwanted = set().union(*(IPTC_STRIP.get(group, ()) for group in groups))
    kept = []
    position = 0
    while data[position:].strip(b"\0"):
        if data[position] != 0x1C or position + 5 > len(data):
            raise ValueError("damaged IPTC block")
        record, number, length = struct.unpack_from(">BBH", data, position + 1)
        end = position + 5 + length
        if length & 0x8000 or end > len(data):
            raise ValueError("damaged IPTC block")
        if (record, number) not in unwanted:
            kept.append(data[position:end])
        position = end
    return b"".join(kept)


def _strip_photoshop_block(data: bytes, groups: frozenset[str]) -> bytes:
    """Remove the named groups from the resources Photoshop keeps in a file.

    Captions and copyright stay. Second copies of the EXIF, the XMP and the
    preview go, because they'd still hold everything. Nothing is kept from the
    first damaged entry on.
    """
    unwanted = set(PHOTOSHOP_COPIES)
    if "device" in groups:
        unwanted.add(0x0421)  # names of the programs that wrote the file
    kept = []
    position = 0
    while data[position:position + 4] in PHOTOSHOP_SIGNATURES and position + 7 <= len(data):
        (number,) = struct.unpack_from(">H", data, position + 4)
        name_end = position + 7 + data[position + 6]
        name_end += (name_end - position) % 2
        if name_end + 4 > len(data):
            break
        (length,) = struct.unpack_from(">I", data, name_end)
        start = name_end + 4
        end = start + length
        if end > len(data):
            break
        if number == 0x0404:
            try:
                records = _strip_iptc_records(data[start:end], groups)
            except ValueError:
                records = b""
            if records:
                kept.append(data[position:name_end] + struct.pack(">I", len(records))
                            + records + b"\0" * (len(records) % 2))
        elif number not in unwanted:
            kept.append(data[position:end] + b"\0" * (length % 2))
        position = end + length % 2
    return b"".join(kept)


def _strip_jpeg_segments(data: bytes, groups: frozenset[str]) -> bytes:
    """Remove metadata from a JPEG without decoding it.

    Keeps the orientation, since the stored pixels stay as they are, and the
    color profile, since colors would shift without it. Anything after the
    picture (motion photo video, extra images) goes too.
    """
    strip_all = "all" in groups
    exif_header, xmp_header = b"Exif\0\0", b"http://ns.adobe.com/xap/1.0/\0"
    photoshop_header = b"Photoshop 3.0\0"
    head: list[bytes] = []
    picture: list[bytes] = []
    photoshop: list[bytes] = []
    orientation = 1

    def segment(marker: int, body: bytes) -> bytes:
        return b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body

    for marker, start, end in _jpeg_segments(data):
        whole, body = data[start:end], data[start + 4:end]
        if marker == 0xD9:
            break
        if marker == 0xE1 and body.startswith(exif_header):
            exif = Image.Exif()
            try:
                exif.load(body)
                orientation = int(exif.get(0x0112, 1))
            except Exception:
                orientation = 1
            cleaned = None if strip_all else _strip_exif_fields(body, groups)
            if cleaned and len(cleaned) < 65534:
                head.append(segment(0xE1, cleaned))
                orientation = 1
        elif marker == 0xE1 and body.startswith(xmp_header) and not strip_all:
            cleaned = _strip_xmp_fields(body[len(xmp_header):], groups | {"container"})
            if cleaned and len(cleaned) + len(xmp_header) < 65534:
                head.append(segment(0xE1, xmp_header + cleaned))
        elif marker == 0xE0 and body.startswith(b"JFIF\0") and len(body) >= 14:
            head.append(segment(0xE0, body[:12] + b"\0\0"))
        elif marker == 0xE2 and body.startswith(b"ICC_PROFILE\0"):
            head.append(whole)
        elif marker == 0xEE and body.startswith(b"Adobe"):
            head.append(whole)
        elif marker == 0xED and body.startswith(photoshop_header) and not strip_all:
            photoshop.append(body[len(photoshop_header):])
        elif marker == 0xFE and not strip_all:
            head.append(whole)
        elif not (0xE0 <= marker <= 0xEF or marker == 0xFE):
            picture.append(whole)
    if photoshop:
        # A long block continues in the next segment.
        block = _strip_photoshop_block(b"".join(photoshop), groups)
        room = 65533 - len(photoshop_header)
        head += [segment(0xED, photoshop_header + block[at:at + room])
                 for at in range(0, len(block), room)]
    if 2 <= orientation <= 8:
        head.insert(0, segment(0xE1, exif_header + b"MM\0*\0\0\0\x08\0\x01\x01\x12\0\x03"
                               b"\0\0\0\x01" + struct.pack(">HH", orientation, 0) + bytes(4)))
    # JFIF has to come first.
    head.sort(key=lambda item: item[1] != 0xE0)
    return b"\xff\xd8" + b"".join(head) + b"".join(picture) + b"\xff\xd9"


# IPTC (record, dataset) pairs: place names, and the program that made the file.
IPTC_STRIP = {
    "gps": {(2, 26), (2, 27), (2, 90), (2, 92), (2, 95), (2, 100), (2, 101)},
    "device": {(2, 65), (2, 70)},
}
# Resources that repeat other metadata: thumbnails, EXIF, XMP, IPTC checksum.
PHOTOSHOP_COPIES = {0x0409, 0x040C, 0x0422, 0x0423, 0x0424, 0x0425}
PHOTOSHOP_SIGNATURES = (b"8BIM", b"MeSa", b"PHUT", b"AgHg", b"DCSR")


def _forget_image_info(img: Image.Image) -> None:
    img.info = {key: img.info[key] for key in KEPT_IMAGE_INFO if key in img.info}
    img._exif = None


def _output_metadata(
    meta: dict, opts: "ConvertOptions", result: "ConvertResult", *, groups: frozenset[str],
) -> dict:
    """The metadata an output may carry. Everything that writes some starts here.

    The color profile stays: whoever drops it has to convert the pixels first.
    """
    if "all" in groups:
        return {key: meta[key] for key in ("icc_profile", *PIXEL_FACTS) if key in meta}
    kept = dict(meta)
    if exif := kept.get("exif"):
        cleaned = _strip_exif_fields(exif, groups) if groups else exif
        if cleaned is None:
            del kept["exif"]
            result.warnings.append("metadata: selective EXIF strip failed; EXIF omitted")
        else:
            kept["exif"] = _refresh_exif(cleaned)
            if groups:
                result.warnings.append(
                    f"metadata: selectively stripped {', '.join(sorted(groups))}"
                )
    if xmp := kept.get("xmp"):
        if isinstance(xmp, str):
            xmp = xmp.encode("utf-8")
        # The pixels are upright, so a stored rotation would turn them again.
        xmp = XMP_ORIENTATION.sub(b"", xmp)
        cleaned = xmp
        if XMP_CONTAINER.search(xmp):
            cleaned = _strip_xmp_fields(xmp, frozenset({"container"})) or xmp
        if groups:
            cleaned = _strip_xmp_fields(cleaned, groups)
        if cleaned is None:
            del kept["xmp"]
            result.warnings.append("metadata: the XMP block couldn't be cleaned, so it was left out")
        else:
            kept["xmp"] = cleaned
    if kept.pop("xmp_packed", False) and not HAS_EXIFTOOL:
        result.warnings.append(
            "metadata: this JPEG XL stores its XMP Brotli-compressed, which can't be read here, "
            "so it wasn't copied")
    return kept


PNG_TEXT_CHUNKS = (b"tEXt", b"zTXt", b"iTXt")


def _png_text_chunks(src: Path, limit: int = 16 << 20) -> list[tuple[bytes, bytes]]:
    """Every text chunk of a PNG file, as it's stored, except the XMP packet.

    AI image tools keep their prompt and workflow here, and other programs a
    comment or a title. Pillow merges them into one dict and loses which
    were compressed, so they're copied as raw chunks.
    """
    chunks: list[tuple[bytes, bytes]] = []
    total = 0
    try:
        with open(src, "rb") as fp:
            if fp.read(8) != b"\x89PNG\r\n\x1a\n":
                return []
            while len(head := fp.read(8)) == 8:
                size, kind = int.from_bytes(head[:4], "big"), head[4:8]
                if kind == b"IEND":
                    break
                if kind in PNG_TEXT_CHUNKS and total + size <= limit:
                    data = fp.read(size)
                    if data.split(b"\0", 1)[0] != b"XML:com.adobe.xmp":
                        chunks.append((kind, data))
                        total += size
                    fp.seek(4, 1)
                else:
                    fp.seek(size + 4, 1)
    except OSError:
        return []
    return chunks


def _png_text_left_out(meta: dict, fmt_pil: str, result: "ConvertResult") -> None:
    """Say so when PNG text chunks can't go into the output format."""
    if fmt_pil != "PNG" and (chunks := meta.get("png_text")):
        names = sorted({data.split(b"\0", 1)[0].decode("latin-1") for _kind, data in chunks})
        shown = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
        _warn(result, f"metadata: {fmt_pil} can't store PNG text ({shown}), so it was left out")


def _metadata_save_args(fmt_pil: str, meta: dict) -> dict:
    """Pillow arguments that embed ``meta`` in one format."""
    arguments = {key: meta[key] for key in ("exif", "icc_profile") if meta.get(key)}
    if meta.get("xmp"):
        if fmt_pil in ("JPEG", "WEBP", "TIFF", "AVIF", "JXL"):
            arguments["xmp"] = meta["xmp"]
        elif fmt_pil == "PNG":
            text = PngImagePlugin.PngInfo()
            text.add_itxt("XML:com.adobe.xmp", meta["xmp"].decode("utf-8", "replace"))
            arguments["pnginfo"] = text
    if fmt_pil == "PNG" and meta.get("png_text"):
        text = arguments.setdefault("pnginfo", PngImagePlugin.PngInfo())
        for kind, data in meta["png_text"]:
            text.add(kind, data)
    return arguments


def _append_tiff_blocks(path: Path, blocks: dict[int, dict], xmp: bytes = b"") -> None:
    """Add EXIF and GPS blocks and an XMP packet to a finished TIFF file.

    They go to the end, followed by a new copy of the first directory that
    points at them. The header changes last, so a failure leaves a valid file.
    """
    with open(path, "r+b") as fp:
        header = fp.read(16)
        order = {b"II": "<", b"MM": ">"}[header[:2]]
        # BigTIFF, for files over 4 GB, is the same thing with wider numbers.
        big = struct.unpack_from(f"{order}H", header, 2)[0] == 43
        counter, wide, size = ("Q", "Q", 20) if big else ("H", "L", 12)
        pointer = 8 if big else 4
        fp.seek(struct.unpack_from(order + wide, header, pointer)[0])
        (count,) = struct.unpack(order + counter, fp.read(struct.calcsize(order + counter)))
        entries = {}
        for _ in range(count):
            entry = fp.read(size)
            entries[struct.unpack_from(f"{order}H", entry)[0]] = entry
        next_directory = fp.read(struct.calcsize(order + wide))

        def end() -> int:
            if fp.seek(0, os.SEEK_END) % 2:
                fp.write(b"\0")
            return fp.tell()

        def add_entry(tag: int, kind: int, length: int, value: int) -> None:
            entries[tag] = struct.pack(f"{order}HH{wide}{wide}", tag, kind, length, value)

        for tag, values in blocks.items():
            block = TiffImagePlugin.ImageFileDirectory_v2(header if big else header[:8], group=tag)
            for key, value in values.items():
                block[key] = value
            offset = end()
            fp.write(block.tobytes(offset))
            add_entry(tag, 16 if big else 4, 1, offset)
        if xmp:
            add_entry(0x02BC, 1, len(xmp), end())
            fp.write(xmp)
        directory = end()
        fp.write(struct.pack(order + counter, len(entries)))
        fp.write(b"".join(entries[tag] for tag in sorted(entries)) + next_directory)
        fp.flush()
        fp.seek(pointer)
        fp.write(struct.pack(order + wide, directory))


def _jpegli_encoder():
    """imagecodecs' Jpegli module when it is installed and working, else None."""
    try:
        from imagecodecs import _jpegli
    except ImportError:
        return None
    return _jpegli if getattr(_jpegli.JPEGLI, "available", False) else None


def _jpegli_bytes(img: Image.Image, arguments: dict) -> bytes:
    """A JPEG written by Jpegli with the same settings and metadata Pillow would write.

    Measured on 12 photos at matched SSIMULACRA2 scores (2026-12-24): 11 to 15%
    smaller than Pillow with 4:2:0 chroma, 4 to 6% smaller at 4:4:4 up to a
    score of 85, and about the same above that.
    """
    import numpy as np

    jpegli = _jpegli_encoder()
    progressive = bool(arguments.get("progressive"))
    data = bytes(jpegli.jpegli_encode(
        np.asarray(img), level=int(arguments.get("quality", 75)),
        subsampling={0: "444", 1: "422", 2: "420"}.get(arguments.get("subsampling", 2), "420"),
        optimize=None if progressive else True, progressive=progressive,
        iccprofile=bytes(arguments["icc_profile"]) if arguments.get("icc_profile") else None,
    ))
    jfif = next(((s, e) for s, m, e in _jpeg_header_segments(data)
                 if m == 0xE0 and data[s + 4:s + 9] == b"JFIF\0"), None)
    if jfif:
        data = data[:jfif[0]] + data[jfif[1]:]
    # Jpegli leaves out the JFIF header that Pillow always writes, and the DPI lives there.
    units, x, y = 0, 1, 1
    if arguments.get("dpi"):
        units = 1
        x, y = (min(max(round(float(v)), 1), 0xFFFF) for v in arguments["dpi"])
    extra = (b"\xff\xe0\x00\x10JFIF\x00\x01\x01" + bytes([units])
             + x.to_bytes(2, "big") + y.to_bytes(2, "big") + b"\x00\x00")
    if exif := arguments.get("exif"):
        exif = exif.tobytes() if isinstance(exif, Image.Exif) else bytes(exif)
        if not exif.startswith(b"Exif\0\0"):
            exif = b"Exif\0\0" + exif
        if len(exif) + 2 > 0xFFFF:
            raise ValueError("EXIF data is too long")
        extra += b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif
    if xmp := arguments.get("xmp"):
        extra += _app1_xmp(xmp.encode("utf-8") if isinstance(xmp, str) else bytes(xmp))
    return data[:2] + extra + data[2:]


def _htj2k_codec():
    """imagecodecs' HTJ2K module (OpenJPH) when it is installed and working, else None."""
    try:
        from imagecodecs import _htj2k
    except ImportError:
        return None
    return _htj2k if getattr(_htj2k.HTJ2K, "available", False) else None


HTJ2K_MISSING = "HTJ2K output requires imagecodecs (pip install imagecodecs)"


def _htj2k_bytes(img: Image.Image, arguments: dict) -> bytes:
    """A bare HTJ2K codestream. Quality 100 is lossless; below that it works like JPEG quality."""
    import numpy as np

    codec = _htj2k_codec()
    if codec is None:
        raise RuntimeError(HTJ2K_MISSING)
    quality = int(arguments.get("quality", 92))
    # imagecodecs reads a level of 1 or less as a quantization step, not a quality.
    level = 0 if quality >= 100 else max(quality, 2)
    return bytes(codec.htj2k_encode(np.asarray(img), level=level))


def _write_image(img: Image.Image, target, fmt_pil: str, arguments: dict) -> None:
    """``img.save``, except that a JPEG asked to use Jpegli is written by imagecodecs, and so is HTJ2K."""
    if fmt_pil == "HTJ2K":
        data = _htj2k_bytes(img, arguments)
        if hasattr(target, "write"):
            target.write(data)
        else:
            Path(target).write_bytes(data)
        return
    if "jpegli" in arguments:
        arguments = dict(arguments)
        if arguments.pop("jpegli") and fmt_pil == "JPEG" and img.mode in ("L", "RGB") and _jpegli_encoder():
            data = _jpegli_bytes(img, arguments)
            if hasattr(target, "write"):
                target.write(data)
            else:
                Path(target).write_bytes(data)
            return
    img.save(target if hasattr(target, "write") else str(target), fmt_pil, **arguments)


def _save_image(
    img: Image.Image, path: Path, fmt_pil: str, arguments: dict, result: "ConvertResult",
) -> None:
    """``img.save``, but TIFF files keep their XMP, EXIF and GPS blocks.

    For TIFF, Pillow ignores the ``xmp`` argument and writes a wrong pointer to
    the Interop block. Compressed files can't have EXIF at all: "Error setting
    from dictionary". So all of it is added to the finished file instead.
    """
    if fmt_pil != "TIFF":
        _write_image(img, path, fmt_pil, arguments)
        return
    arguments = dict(arguments)
    xmp = arguments.pop("xmp", b"")
    exif = Image.Exif()
    if stored := arguments.pop("exif", None):
        exif.load(stored)
    nested = [tag for tag in (0x8769, 0x8825) if tag in exif]
    blocks = {tag: dict(exif.get_ifd(tag)) for tag in nested}
    # The Interop block sits inside the EXIF block, so read it before that goes.
    if 0xA005 in blocks.get(0x8769, {}):
        blocks[0x8769][0xA005] = dict(exif.get_ifd(0xA005))
    for tag in nested:
        del exif[tag]
    if len(exif):
        arguments["exif"] = exif.tobytes()
    img.save(str(path), fmt_pil, **arguments)
    if blocks or xmp:
        try:
            _append_tiff_blocks(path, blocks, xmp)
        except (OSError, ValueError, KeyError, struct.error) as exc:
            result.warnings.append(f"metadata: the camera and GPS details couldn't be added ({exc})")


DEEP_GRAY_MODES = ("I;16", "I;16L", "I;16B", "I;16N", "I", "F")
GRAY_MODES = ("1", "L", "LA", *DEEP_GRAY_MODES)
# The pictures each kind of color profile can describe.
PROFILE_MODES = {
    "RGB": ("RGB", "RGBA", "RGBX", "P", "PA", *GRAY_MODES),
    "GRAY": GRAY_MODES,
    "CMYK": ("CMYK",),
    "Lab": ("LAB",),
}
# What each format can store. Pillow accepts more, but then clips or drops things.
FORMAT_MODES = {
    "JPEG": ("L", "RGB"),
    "PNG": ("1", "L", "LA", "P", "RGB", "RGBA", "I;16"),
    "WEBP": ("RGB", "RGBA"),
    "AVIF": ("L", "RGB", "RGBA"),
    "TIFF": ("1", "L", "LA", "P", "RGB", "RGBA", "I;16", "I", "F", "CMYK", "LAB"),
    "JXL": ("L", "LA", "RGB", "RGBA", "I;16"),
    "HTJ2K": ("L", "RGB", "RGBA", "I;16"),
}
# Things about the pixels that Pillow doesn't pass on. See _pixel_facts.
PIXEL_FACTS = ("bit_depth", "color_code", "white_is_zero")


def _warn(result: "ConvertResult", text: str) -> None:
    """Add a warning once, however many pages or frames it applies to."""
    if text not in result.warnings:
        result.warnings.append(text)


@functools.lru_cache(maxsize=1)
def _srgb_profile() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _profile_space(profile: bytes) -> str:
    return profile[16:20].decode("ascii", "replace").strip()


def _primaries_profile(name: str, primaries: tuple) -> bytes:
    """Build a color profile with sRGB's brightness curve and other primaries."""
    def number(value: float) -> bytes:
        return struct.pack(">i", round(value * 65536))

    def text(value: str) -> bytes:
        encoded = value.encode("utf-16-be")
        return b"mluc" + bytes(4) + struct.pack(">II", 1, 12) + b"enUS" + struct.pack(
            ">II", len(encoded), 28) + encoded

    def color(values) -> bytes:
        return b"XYZ " + bytes(4) + b"".join(map(number, values))

    white = (0.9642, 1.0, 0.8249)
    curve = b"para" + bytes(4) + struct.pack(">HH", 3, 0) + b"".join(
        map(number, (2.4, 1 / 1.055, 0.055 / 1.055, 1 / 12.92, 0.04045)))
    tags = {b"desc": text(name), b"cprt": text("Public domain"), b"wtpt": color(white)}
    for channel, values in zip("rgb", primaries):
        tags[f"{channel}XYZ".encode()] = color(values)
        tags[f"{channel}TRC".encode()] = curve
    table, body = b"", b""
    start = 132 + 12 * len(tags)
    for tag, value in tags.items():
        table += tag + struct.pack(">II", start + len(body), len(value))
        body += value + bytes(-len(value) % 4)
    header = (
        bytes(8) + b"\4\x20\0\0mntrRGB XYZ " + struct.pack(">6H", 2026, 1, 1, 0, 0, 0)
        + b"acsp" + bytes(28) + b"".join(map(number, white)) + bytes(48)
    )
    data = header + struct.pack(">I", len(tags)) + table + body
    return struct.pack(">I", len(data)) + data[4:]


# Colors that files name by an ITU-T H.273 number instead of a profile. The rows
# are red, green and blue as D50 XYZ.
WIDE_PRIMARIES = {
    12: ("Display P3", (
        (0.51512, 0.24120, -0.00105), (0.29198, 0.69225, 0.04189), (0.15710, 0.06657, 0.78407))),
    9: ("Rec. 2020", (
        (0.67348, 0.27904, -0.00194), (0.16566, 0.67535, 0.02998), (0.12505, 0.04561, 0.79685))),
}
HDR_CURVES = {16: "pq", 18: "hlg"}


def _pixel_facts(img: Image.Image, src: Path) -> dict:
    """What a file says about its pixels that Pillow doesn't pass on.

    Call it before ``load()``, which forgets how the file stores them.
    """
    facts: dict = {}
    tags = getattr(img, "tag_v2", None)
    depth, code = img.info.get("bit_depth"), None
    if tags is not None:
        depth = max(tags.get(258) or (8,))
        facts["white_is_zero"] = tags.get(262) == 0
        # Every page has its own.
        facts["icc_profile"] = tags.get(34675)
    elif img.format in ("PNG", "AVIF"):
        with open(src, "rb") as fp:
            head = fp.read(1 << 18)
        if img.format == "PNG":
            depth = head[24]
            clear = img.info.get("transparency")
            if depth == 16 and isinstance(clear, tuple):
                # Pillow keeps the top 8 bits of the pixels, but not of this.
                img.info["transparency"] = tuple(value >> 8 for value in clear)
            at = head.find(b"\0\0\0\4cICP")
            if at > 0:
                code = head[at + 8], head[at + 9]
        else:
            at = head.find(b"av1C")
            if 0 < at < len(head) - 6:
                depth = {0x40: 10, 0x60: 12}.get(head[at + 6] & 0x60, 8)
            at = head.find(b"colrnclx")
            if 0 < at < len(head) - 12 and not (b"tmap" in head and img.info.get("icc_profile")):
                code = struct.unpack_from(">HH", head, at + 8)
    elif nclx := img.info.get("nclx_profile"):
        code = nclx["color_primaries"], nclx["transfer_characteristics"]
    if not depth:
        stored_as = str(img.tile[0][3]) if img.tile else img.mode
        depth = 16 if "16" in stored_as else 32 if img.mode in ("I", "F") else 8
    facts["bit_depth"] = depth
    if code:
        facts["color_code"] = tuple(map(int, code))
        if code[0] in WIDE_PRIMARIES and code[1] in (1, 6, 13, 14, 15) and not img.info.get("icc_profile"):
            facts["icc_profile"] = _primaries_profile(*WIDE_PRIMARIES[code[0]])
    return facts


_HIGH_BIT_TO_8_LUT = bytes(min(255, value >> 8) for value in range(65536))


def _level_gray(img: Image.Image, meta: dict) -> Image.Image:
    """Make 0 black and 65535 white in 16-bit gray.

    Pillow leaves the values of 12-bit files as they are, and doesn't turn the
    ones around that count from white to black.
    """
    depth, white_is_zero = meta.get("bit_depth", 16), meta.pop("white_is_zero", False)
    if img.mode in ("I", "F"):
        # Resizing adds values past black and white, so settle on those first.
        img.info["gray_range"] = _gray_range(img)
    if not img.mode.startswith("I;16"):
        return img
    if img.mode != "I;16":
        img = img.convert("I").convert("I;16")
    if 8 < depth < 16:
        step = 1 << (16 - depth)
        img = img.point(lambda value: value * step)
    if white_is_zero:
        img = img.point(lambda value: value * -1 + 65535)
    return img


def _finite_extrema(img: Image.Image) -> tuple[float, float]:
    low, high = img.getextrema()
    if math.isfinite(low) and math.isfinite(high):
        return low, high
    try:
        import numpy as np
    except ImportError:
        raise RuntimeError("this image has undefined values, and reading it needs numpy") from None
    values = np.asarray(img)
    known = values[np.isfinite(values)]
    return (float(known.min()), float(known.max())) if known.size else (0.0, 0.0)


def _gray_range(img: Image.Image) -> tuple[float, float]:
    """The values that mean black and white in 32-bit gray, which files don't say.

    Fractions up to 1 and the 8 and 16-bit ranges are the usual ones. A few
    brighter pixels, like highlights, don't change which one it is. Anything
    else is stretched to fit.
    """
    low, high = _finite_extrema(img)
    sample = img.resize((64, 64), Image.Resampling.NEAREST)
    values = sorted(filter(math.isfinite, array("f" if img.mode == "F" else "i", sample.tobytes())))
    fractions = img.mode == "F" and any(value % 1 for value in (high, *values))
    if img.mode == "F" and low >= -0.25:
        if high <= 1 or (fractions and values and values[len(values) * 9 // 10] <= 1):
            return 0, 1
        if fractions and high <= 10:
            return 0, high
    for white in (255, 65535):
        if (0 <= low and high <= white) or (
                fractions and low >= -0.1 * white and white / 2 <= high <= 1.5 * white):
            return 0, white
    return low, high


def _reduce_depth(img: Image.Image, bits: int = 8) -> Image.Image:
    """Bring deep gray to 8 or 16 bits by scaling it. Pillow would clip it."""
    if img.mode not in DEEP_GRAY_MODES:
        return img
    if img.mode.startswith("I;16"):
        whole = img.convert("I")
        if bits == 16:
            return img if img.mode == "I;16" else whole.convert("I;16")
        gray = whole.point(_HIGH_BIT_TO_8_LUT, "L")
        clear = img.info.get("transparency")
        if isinstance(clear, int) and 0 <= clear < 65536:
            table = bytearray(b"\xff" * 65536)
            table[clear] = 0
            gray.info.pop("transparency", None)
            gray.putalpha(whole.point(bytes(table), "L"))
        return gray
    low, high = img.info.get("gray_range") or _gray_range(img)
    if not all(map(math.isfinite, img.getextrema())):
        import numpy as np
        img = Image.fromarray(np.nan_to_num(np.asarray(img), nan=low, posinf=high, neginf=low))
    scale = (255 if bits == 8 else 65535) / ((high - low) or 1)
    offset = 0.5 - low * scale
    scaled = img.convert("F").point(lambda value: value * scale + offset)
    return scaled.convert("L") if bits == 8 else scaled.convert("I").convert("I;16")


def _plain_channels(img: Image.Image) -> Image.Image:
    """Turn palette and black-and-white pixels into real colors."""
    if img.mode == "1":
        return img.convert("L")
    if img.mode == "PA" or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    return img.convert("RGB") if img.mode == "P" else img


@functools.lru_cache(maxsize=32)
def _profile_works(profile: bytes) -> bool:
    """False for a damaged profile. One with missing parts opens, but can't convert."""
    mode = {"RGB": "RGB", "GRAY": "L", "CMYK": "CMYK", "Lab": "LAB"}.get(_profile_space(profile))
    try:
        if mode:
            _convert_profile(Image.new(mode, (1, 1)), profile)
        else:
            ImageCms.ImageCmsProfile(io.BytesIO(profile))
        return True
    except Exception:
        return False


def _check_profile(img: Image.Image, meta: dict, result: "ConvertResult") -> None:
    """Leave out a color profile that describes another kind of picture."""
    profile = meta.get("icc_profile")
    if not profile:
        return
    space = _profile_space(profile)
    if not _profile_works(profile):
        del meta["icc_profile"]
        _warn(result, "the color profile is damaged, so it was left out")
        return
    if img.mode not in PROFILE_MODES.get(space, ()):
        del meta["icc_profile"]
        _warn(result, f"the color profile was left out, because it's for {space or 'unknown'} "
                      f"colors and the picture is {img.mode}")


def _convert_profile(img: Image.Image, profile: bytes, target=None) -> Image.Image:
    """Convert to ``target`` (sRGB by default), keeping transparency and gray."""
    source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
    space = source.profile.xcolor_space.strip()
    mode = {"RGB": "RGB", "GRAY": "L", "CMYK": "CMYK", "Lab": "LAB"}.get(space)
    if mode is None:
        raise ValueError(f"unsupported color profile type {space}")
    gray = img.mode in GRAY_MODES
    alpha = img.convert("RGBA").getchannel("A") if has_transparency(img) else None
    if mode == "L" and img.mode == "I;16":
        mode = "I;16"  # all 16 bits count: a linear profile needs them in the shadows
    else:
        img = _reduce_depth(img)
    converted = ImageCms.profileToProfile(
        img if img.mode == mode else img.convert(mode),
        source, target or ImageCms.createProfile("sRGB"), outputMode="RGB",
        # The shortcut Little CMS takes for gray gets dark tones wrong by up to 9 levels.
        flags=ImageCms.Flags.NOOPTIMIZE if space == "GRAY" else ImageCms.Flags.NONE,
    )
    if gray and target is None:
        converted = converted.convert("L")
    if alpha is not None:
        converted.putalpha(alpha)
    return converted


@functools.lru_cache(maxsize=32)
def _profile_is_srgb(profile: bytes) -> bool:
    """True when a profile means what no profile means.

    Its name can't tell: linear profiles are called "sRGB ..." too.
    """
    if _profile_space(profile) != "RGB":
        return False
    steps = range(0, 256, 51)
    colors = [(r, g, b) for r in steps for g in steps for b in steps]
    colors += [(level, level, level) for level in range(256)]
    chart = Image.new("RGB", (len(colors), 1))
    chart.putdata(colors)
    changed = ImageChops.difference(chart, _convert_profile(chart, profile))
    return max(high for _low, high in changed.getextrema()) <= 2


def _to_srgb(img: Image.Image, meta: dict, result: "ConvertResult") -> Image.Image:
    """Convert to sRGB and name that in ``meta``. Returns ``img`` if it already is.

    Gray stays gray and then has no profile, since plain gray already means sRGB.
    """
    profile = meta.pop("icc_profile", None)
    if img.mode == "LAB" and not profile:
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
    if profile:
        try:
            if not _profile_is_srgb(profile):
                img = _convert_profile(img, profile)
        except Exception as e:
            _warn(result, f"the color profile couldn't be read, so colors may shift: {e}")
            profile = None
    if img.mode == "CMYK":
        img = img.convert("RGB")
        _warn(result, "CMYK without a usable color profile was converted by a simple formula, "
                      "so colors may be a little off")
    elif img.mode not in GRAY_MODES and img.mode not in ("RGB", "RGBA", "P", "PA"):
        img = img.convert("RGB")
    if profile and img.mode not in GRAY_MODES:
        meta["icc_profile"] = _srgb_profile()
    return img


def _drop_profile(img: Image.Image, meta: dict, result: "ConvertResult") -> Image.Image:
    """Take the color profile off an image without changing how it looks."""
    profile = meta.get("icc_profile")
    if not profile:
        return img
    if img.mode in DEEP_GRAY_MODES:
        # Converting would cost the extra depth.
        del meta["icc_profile"]
        _warn(result, "the color profile was removed without converting "
                      f"({meta.get('bit_depth', 16)}-bit gray), so brightness may shift")
        return img
    img = _to_srgb(img, meta, result)
    meta.pop("icc_profile", None)
    return img


def _use_profile(
    img: Image.Image, meta: dict, spec: str, result: "ConvertResult",
) -> Image.Image:
    """Give a picture the profile someone chose: "sRGB" or an .icc file.

    A picture with a profile is converted. One without is taken to be in the
    chosen colors already.
    """
    if spec.lower() in ("srgb", "srgb-v4"):
        target = _srgb_profile()
    elif Path(spec).is_file():
        target = Path(spec).read_bytes()
    else:
        raise ValueError(f"unknown profile preset or missing .icc file: {spec}")
    chosen = ImageCms.ImageCmsProfile(io.BytesIO(target))
    if _profile_space(target) != "RGB":
        raise ValueError(f"the profile is for {_profile_space(target)} colors, not RGB")
    if img.mode in DEEP_GRAY_MODES:
        raise ValueError("deep gray images can't have an RGB profile")
    if img.mode not in PROFILE_MODES["RGB"]:
        img = _to_srgb(img, meta, result)
    if source := meta.get("icc_profile"):
        img = _convert_profile(img, source, chosen)
    if img.mode in GRAY_MODES:
        img = img.convert("RGBA" if img.mode == "LA" else "RGB")
    meta["icc_profile"] = target
    return img


def _parse_color(spec: str) -> tuple[int, int, int, int]:
    """Read "white", "transparent", "#RRGGBB" or "#RRGGBBAA", with or without the #."""
    from PIL import ImageColor
    text = str(spec).strip()
    if text.lower() == "transparent":
        return 0, 0, 0, 0
    for candidate in (text, f"#{text}"):
        try:
            color = ImageColor.getrgb(candidate)
        except ValueError:
            continue
        return color if len(color) == 4 else (*color, 255)
    raise ValueError(f"unknown color: {text}")


def _solid_color(spec: str) -> str:
    """Return a color name that can go behind a picture, or raise ValueError."""
    text = str(spec).strip()
    if _parse_color(text)[3] != 255:
        raise ValueError(f"not a solid color: {text}")
    return text


def _match_color(
    img: Image.Image, meta: dict, color: tuple[int, int, int, int], result: "ConvertResult",
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """The numbers that give ``color`` in a picture with this profile.

    The picture only changes when its profile works one way, like a scanner's.
    """
    profile = meta.get("icc_profile")
    if not profile or _profile_space(profile) != "RGB" or _profile_is_srgb(profile):
        return img, color
    try:
        dot = _convert_profile(
            Image.new("RGB", (1, 1), color[:3]), _srgb_profile(),
            ImageCms.ImageCmsProfile(io.BytesIO(profile)))
    except Exception:
        return _to_srgb(img, meta, result), color
    return img, (*dot.getpixel((0, 0)), color[3])


def _flatten(img: Image.Image, color: tuple[int, int, int, int]) -> Image.Image:
    """Put a see-through picture on a solid color."""
    base = Image.new("RGBA", img.size, (*color[:3], 255))
    base.alpha_composite(img.convert("RGBA"))
    neutral = img.mode in GRAY_MODES and len(set(color[:3])) == 1
    return base.convert("L" if neutral else "RGB")


def _fit_for_format(
    img: Image.Image, meta: dict, out_fmt: str, result: "ConvertResult", background: str = "white",
) -> Image.Image:
    """Give a picture the channels a format can store, and colors that match its profile."""
    modes = FORMAT_MODES.get(out_fmt)
    if modes is None:
        return img  # a plugin's own format
    gray, deep = img.mode in GRAY_MODES, img.mode in DEEP_GRAY_MODES
    clear = has_transparency(img)
    profile = meta.get("icc_profile")
    if not gray and img.mode not in modes and img.mode not in ("P", "PA", "RGBA"):
        img = _to_srgb(img, meta, result)
    elif profile and out_fmt in ("JXL", "HTJ2K"):
        if not _profile_is_srgb(profile) and _profile_space(profile) != "GRAY":
            _warn(result, "jxl: colors were converted to sRGB, "
                          "because the JPEG XL writer can't store a color profile" if out_fmt == "JXL" else
                          "htj2k: colors were converted to sRGB, "
                          "because an HTJ2K codestream can't store a color profile")
        img = _to_srgb(img, meta, result)
        meta.pop("icc_profile", None)
    elif profile and gray and (
        out_fmt in ("WEBP", "AVIF") or (clear and out_fmt == "JPEG")
        or (_profile_space(profile) == "RGB" and (not deep or _profile_is_srgb(profile)))
    ):
        # These have no place for a gray profile, or no use for an RGB one.
        img = _to_srgb(img, meta, result)

    img = _reduce_depth(img, 16 if "I;16" in modes else 8) if img.mode not in modes else img
    if clear and out_fmt == "JPEG":
        img = _flatten(*_match_color(img, meta, _parse_color(_solid_color(background)), result))
    elif img.mode == "PA" or (img.mode == "P" and out_fmt != "PNG"):
        img = _plain_channels(img)
    if img.mode not in modes:
        if img.mode in ("LA", "RGBA") and "RGBA" in modes:
            img = img.convert("RGBA")
        else:
            img = img.convert("L" if gray and "L" in modes else "RGB")

    before, after = meta.get("bit_depth", 8), 8
    if img.mode in DEEP_GRAY_MODES:
        after = 16 if img.mode == "I;16" else 32
    if before > after:
        if gray and not clear and out_fmt in ("JPEG", "WEBP", "AVIF"):
            hint = ". PNG, TIFF and JPEG XL keep 16-bit gray"
        elif not gray:
            hint = ". Every format here stores photos with 8 bits per color, JPEG XL included"
        else:
            hint = ""
        _warn(result, f"depth: the {before}-bit original was reduced to {after}-bit{hint}")
    return img


# Never copied: the encoder already wrote the right color profile, and stored
# previews show the picture as it was before any edit.
EXIFTOOL_NEVER_COPY = (
    "--ICC_Profile:all", "--IFD1:all", "--ThumbnailImage", "--ThumbnailTIFF",
    "--PhotoshopThumbnail", "--XMP-xmp:Thumbnails", "--PreviewImage",
    "--PreviewTIFF", "--JpgFromRaw", "--JpgFromRaw2", "--OtherImage",
    # Descriptions of a video or HDR layer that the output doesn't have.
    "--XMP-GCamera:MotionPhoto*", "--XMP-GCamera:MicroVideo*",
    "--XMP-GContainer:all", "--XMP-hdrgm:all",
    # PNG text chunks are copied as stored by the encoder. ExifTool would
    # write compressed ones back uncompressed.
    "--PNG:all",
)
EXIFTOOL_STRIP = {
    "gps": (
        "--GPS:all", "--*GPS*", "--*Latitude*", "--*Longitude*", "--*Altitude*",
        "--IPTC:City", "--IPTC:Sub-location", "--IPTC:Province-State",
        "--IPTC:Country-Primary*", "--IPTC:ContentLocation*",
        "--MakerNotePanasonic*", "--MakerNoteLeica*", "--MakerNoteRicoh*", "--MakerNoteSamsung*",
    ),
    "device": (
        "--MakerNotes:all", "--MakerNote*", "--Make", "--Model", "--Software", "--HostComputer",
        "--*SerialNumber*", "--Lens*", "--CameraOwnerName", "--OwnerName",
        "--CameraLabel", "--UniqueCameraModel", "--LocalizedCameraModel",
        "--XiaomiSettings", "--XiaomiModel", "--OriginatingProgram", "--ProgramVersion",
        "--*Firmware*", "--*Software*", "--Photoshop:WriterName", "--Photoshop:ReaderName",
    ),
}


@contextmanager
def _exiftool_source(src: Path):
    """Yield a path ExifTool's -tagsFromFile reads as written.

    It expands %d, %f and similar codes there and has no way to escape them, so
    a photo such as "100%free.jpg" is read through a copy with a plain name.
    """
    src = Path(os.path.abspath(src))
    if "%" not in str(src):
        yield src
        return
    with tempfile.TemporaryDirectory(prefix="imgconverter-") as folder:
        copy = Path(folder) / f"source{src.suffix}"
        shutil.copyfile(src, copy)
        yield copy


def _run_exiftool_copy(
    src: Path, dst: Path, strip_groups: frozenset[str] | None = None,
    *, copy: bool = True, dpi: tuple[int, int] | None = None, changes=(),
) -> tuple[bool, str]:
    """Copy metadata from src into dst, then apply ``changes`` (ExifTool arguments).

    The untouched file stays beside dst as "<name>_original" so the caller can
    go back to it when the result doesn't decode.
    """
    if not HAS_EXIFTOOL:
        return False, "exiftool not installed"
    groups = strip_groups or frozenset()
    if "all" in groups:
        return False, "strip-all: skipping exiftool copy"
    try:
        with _exiftool_source(src) as readable:
            arguments = ["-P"]
            if dst.suffix.lower() == ".jxl":
                # A JPEG XL file without EXIF is a bare picture. ExifTool only puts
                # it in a container, which tags need, when minor errors are allowed.
                arguments.append("-m")
            if copy:
                arguments += ["-tagsFromFile", readable, "-all:all", *EXIFTOOL_NEVER_COPY]
                for group in sorted(groups):
                    arguments += EXIFTOOL_STRIP.get(group, ())
                if "gps" in groups and _maker_note_has_place(src):
                    arguments += ["--MakerNotes:all", "--MakerNote*"]
                if groups:
                    # The encoder wrote the cleaned XMP. The source still has it all.
                    arguments.append("--XMP:all")
                if dpi:
                    arguments += [
                        "--XResolution", "--YResolution", "--ResolutionUnit", "--PNG-pHYs:all",
                    ]
                # The pixels are upright already. "#" makes 1 a number: a plain
                # "1" is looked up as text and matches "Rotate 180".
                arguments += ["-IFD0:Orientation#=1", "-XMP-tiff:Orientation="]
                if dpi:
                    arguments += [
                        f"-IFD0:XResolution={dpi[0]}", f"-IFD0:YResolution={dpi[1]}",
                        "-IFD0:ResolutionUnit#=2",
                    ]
            arguments += [*changes, os.path.abspath(dst)]
            proc = _run_exiftool(arguments)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "exiftool failed").strip()
        suffix = ""
        if groups:
            suffix = f" (stripped: {', '.join(sorted(groups))})"
        return True, f"metadata copied{suffix}"
    except subprocess.TimeoutExpired:
        return False, "exiftool timed out"
    except Exception as e:
        return False, str(e)


def _undo_exiftool(dst: Path) -> bool:
    """Put back the file as it was before ExifTool changed it."""
    untouched = dst.with_name(dst.name + "_original")
    if not untouched.exists():
        return False
    os.replace(untouched, dst)
    return True


try:
    from PyQt6.QtCore import (
        Qt, QThread, pyqtSignal, QTimer, QSettings, QSize, QUrl, QLocale,
        QTranslator, QPointF, QRectF,
    )
    from PyQt6.QtGui import (
        QFont, QColor, QPalette, QIcon, QPixmap, QPainter, QPainterPath, QPen, QAction,
        QDragEnterEvent, QDropEvent, QShortcut, QKeySequence,
    )
    from PyQt6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QLabel, QPushButton, QFileDialog, QComboBox, QSpinBox, QDoubleSpinBox, QSlider,
        QProgressBar, QPlainTextEdit, QCheckBox, QGroupBox, QGridLayout,
        QFrame, QSplitter, QStatusBar, QMessageBox, QLineEdit, QStyle,
        QSystemTrayIcon, QMenu, QToolButton, QScrollArea, QSizePolicy,
        QDialog, QTableWidget, QTableWidgetItem, QHeaderView,
        QAbstractItemView, QInputDialog, QStackedWidget, QColorDialog,
    )
    HAS_PYQT6 = True
except ImportError:
    HAS_PYQT6 = False
    if not _CLI_ONLY:
        print("[ERROR] PyQt6 is required for GUI mode. Install it:\n"
              "  pip install PyQt6>=6.8\n"
              "Or use CLI mode: imgconverter --input ./photos --format jpeg",
              file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)

    class _Stub:
        pass

    def _signal_stub(*a, **kw):
        return None

    QThread = QMainWindow = QWidget = _Stub
    pyqtSignal = _signal_stub
    Qt = QSettings = QSize = QUrl = QLocale = QTranslator = QPointF = QRectF = _Stub
    QFont = QColor = QPalette = QIcon = QPixmap = QPainter = QPainterPath = QPen = QAction = _Stub
    QDragEnterEvent = QDropEvent = QShortcut = QKeySequence = _Stub
    QApplication = QVBoxLayout = QHBoxLayout = QStackedWidget = _Stub
    QLabel = QPushButton = QFileDialog = QComboBox = QSpinBox = QDoubleSpinBox = QSlider = _Stub
    QProgressBar = QPlainTextEdit = QCheckBox = QGroupBox = QGridLayout = _Stub
    QFrame = QSplitter = QStatusBar = QMessageBox = QLineEdit = QStyle = _Stub
    QSystemTrayIcon = QMenu = QToolButton = QScrollArea = QSizePolicy = _Stub
    QDialog = QTableWidget = QTableWidgetItem = QHeaderView = _Stub
    QAbstractItemView = QInputDialog = _Stub
    QTimer = _Stub


def _normalize_gui_locale(value: object) -> str | None:
    """Return a supported language code, ignoring regional variants."""
    if value is None:
        return None
    raw = str(value).strip().replace("_", "-").lower()
    if not raw:
        return None
    language = raw.split("-", 1)[0]
    return language if language in GUI_LOCALE_NAMES and language != "system" else None


def _gui_locale_preference() -> str:
    """Read the persisted GUI language preference without trusting its shape."""
    try:
        raw = _app_settings().value(GUI_LOCALE_SETTING, "system")
    except Exception:
        return "system"
    normalized = _normalize_gui_locale(raw)
    if normalized:
        return normalized
    return "system"


def _system_gui_locale() -> str:
    try:
        return _normalize_gui_locale(QLocale.system().name()) or "en"
    except Exception:
        return "en"


def _catalog_completeness() -> dict[str, float]:
    """How much of each language is translated, from translations/catalogs.json."""
    for catalog in filter(None, (_translation_catalog_path(code) for code in GUI_LOCALE_NAMES
                                 if code not in ("system", "en"))):
        try:
            data = json.loads((catalog.parent / "catalogs.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        shares = {}
        for code, counts in data.items() if isinstance(data, dict) else ():
            try:
                shares[code] = int(counts["done"]) / max(1, int(counts["total"]))
            except (KeyError, TypeError, ValueError):
                continue
        return shares
    return {}


def _offered_gui_locales() -> tuple[tuple[str, str], ...]:
    """The language picker's choices: English, and catalogs that are nearly done."""
    shares = _catalog_completeness()
    return tuple(
        (code, label) for code, label in GUI_LOCALE_OPTIONS
        if code in ("system", "en") or shares.get(code, 0) >= GUI_LOCALE_MIN_DONE
    )


def _resolve_gui_locale(explicit: str | None = None) -> str:
    """Resolve an explicit override, persisted choice, or OS language."""
    if explicit is not None:
        raw = str(explicit).strip().lower()
        if raw in ("", "system", "auto", "default"):
            locale = _system_gui_locale()
        else:
            locale = _normalize_gui_locale(raw) or "en"
    else:
        preference = _gui_locale_preference()
        locale = preference if preference != "system" else _system_gui_locale()
    if locale != "en" and locale not in dict(_offered_gui_locales()):
        _diag_log(f"GUI locale {locale!r} is too incomplete to use; using English")
        return "en"
    return locale


def _third_party_notices_path() -> Path | None:
    """THIRD_PARTY_NOTICES.txt inside the packaged app, beside it, or in a checkout."""
    roots = [Path(meipass)] if (meipass := getattr(sys, "_MEIPASS", None)) else []
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    return next((root / "THIRD_PARTY_NOTICES.txt" for root in roots
                 if (root / "THIRD_PARTY_NOTICES.txt").is_file()), None)


def _translation_catalog_path(locale: str) -> Path | None:
    """Locate a compiled catalog in source, wheel, or PyInstaller layouts."""
    if locale == "en":
        return None
    roots: list[Path] = []
    if meipass := getattr(sys, "_MEIPASS", None):
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    roots.extend((Path(sys.prefix), Path(sys.prefix) / "share" / "imgconverter"))
    seen: set[Path] = set()
    for root in roots:
        catalog = root / "translations" / f"imgconverter_{locale}.qm"
        if catalog in seen:
            continue
        seen.add(catalog)
        if catalog.is_file():
            return catalog
    return None


def _install_gui_translator(app, explicit: str | None = None) -> tuple[str, Path | None]:
    """Install the selected Qt catalog before any translatable widget exists."""
    locale = _resolve_gui_locale(explicit)
    app.setProperty("imgconverterLocale", locale)
    catalog = _translation_catalog_path(locale)
    if locale == "en" or catalog is None:
        if locale != "en":
            _diag_log(f"GUI locale {locale!r} has no compiled catalog; using English")
            app.setProperty("imgconverterLocale", "en")
            locale = "en"
        return locale, None
    translator = QTranslator(app)
    if not translator.load(str(catalog)) or not app.installTranslator(translator):
        _diag_log(f"GUI locale catalog failed to load: {catalog}")
        app.setProperty("imgconverterLocale", "en")
        return "en", None
    # Keep an explicit Python reference as well as the Qt parent ownership.
    app._imgconverter_translator = translator
    return locale, catalog

# ── ImgConverter Midnight Palette ─────────────────────────────────────────────
CAT = {
    "base":      "#08111f", "mantle":   "#0d1727", "crust":    "#050b14",
    "surface0":  "#111c2e", "surface1": "#22314a", "surface2": "#354866",
    "overlay0":  "#64748b", "overlay1": "#7d8da6", "overlay2": "#96a5bc",
    "text":      "#eef2ff", "subtext0": "#a9b5ca", "subtext1": "#c2cbe0",
    "lavender":  "#9aa7ff", "blue":     "#7183ff", "sapphire": "#5da9ff",
    "sky":       "#67d5ef", "teal":     "#5eead4", "green":    "#4ade80",
    "yellow":    "#fbbf24", "peach":    "#fb923c", "maroon":   "#fb7185",
    "red":       "#fb5c68", "mauve":    "#a78bfa", "pink":     "#f0abfc",
    "flamingo":  "#fda4af", "rosewater":"#ffe4e6",
}

_STAT_FONT = "font-size: 18px; font-weight: 700;"
STAT_VALUE_STYLE = f"color: {CAT['text']}; {_STAT_FONT}"
STAT_SUCCESS_STYLE = f"color: {CAT['green']}; {_STAT_FONT}"

STYLESHEET = f"""
QMainWindow {{
    background-color: {CAT['base']};
}}
QWidget {{
    background-color: {CAT['base']};
    color: {CAT['text']};
    font-family: 'Segoe UI', 'Inter', sans-serif;
    font-size: 13px;
}}
QScrollArea, QScrollArea > QWidget > QWidget {{
    background-color: transparent;
}}
QDialog {{
    background-color: {CAT['base']};
}}
QLabel, QCheckBox {{
    background-color: transparent;
}}
QFrame#appHeader {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
}}
QFrame#activityPanel, QFrame#summaryPanel {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface1']};
    border-radius: 8px;
}}
QFrame#summaryEmpty {{
    background-color: {CAT['base']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
}}
QFrame#dropZone {{
    background-color: {CAT['base']};
    border: 1px dashed {CAT['overlay0']};
    border-radius: 8px;
}}
QFrame#dropZone[dragActive="true"] {{
    background-color: {CAT['surface0']};
    border: 2px solid {CAT['blue']};
}}
QLabel#dropZoneTitle, QLabel#sectionTitle {{
    color: {CAT['text']};
    font-size: 16px;
    font-weight: 800;
}}
QLabel#summaryHeadline {{
    color: {CAT['text']};
    font-size: 14px;
    font-weight: 800;
}}
QLabel#summaryHeadline[tone="success"] {{ color: {CAT['green']}; }}
QLabel#summaryHeadline[tone="warning"] {{ color: {CAT['yellow']}; }}
QLabel#summaryHeadline[tone="danger"] {{ color: {CAT['red']}; }}
QLabel#summaryDetail {{
    color: {CAT['subtext0']};
    font-size: 12px;
}}
QLabel#progressLabel {{
    color: {CAT['subtext0']};
    font-size: 11px;
    font-weight: 700;
}}
QLabel#progressLabel[tone="active"] {{ color: {CAT['blue']}; }}
QLabel#progressLabel[tone="success"] {{ color: {CAT['green']}; }}
QLabel#progressLabel[tone="warning"] {{ color: {CAT['yellow']}; }}
QLabel#progressLabel[tone="danger"] {{ color: {CAT['red']}; }}
QLabel#appTitle {{
    color: {CAT['text']};
    font-size: 22px;
    font-weight: 800;
}}
QLabel#appVersion {{
    color: {CAT['overlay2']};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#appSubtitle {{
    color: {CAT['subtext0']};
    font-size: 12px;
}}
QLabel#workflowState {{
    color: {CAT['lavender']};
    background-color: {CAT['surface0']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 700;
}}
QLabel#workflowState[tone="active"] {{
    color: {CAT['blue']};
    border-color: {CAT['blue']};
    background-color: {CAT['surface0']};
}}
QLabel#workflowState[tone="success"] {{
    color: {CAT['green']};
    border-color: {CAT['green']};
    background-color: {CAT['mantle']};
}}
QLabel#workflowState[tone="warning"] {{
    color: {CAT['yellow']};
    border-color: {CAT['yellow']};
    background-color: {CAT['surface0']};
}}
QLabel#workflowState[tone="danger"] {{
    color: {CAT['red']};
    border-color: {CAT['red']};
    background-color: {CAT['surface0']};
}}
QLabel#fieldLabel {{
    color: {CAT['subtext1']};
    font-size: 12px;
    font-weight: 600;
}}
QGroupBox {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
    margin-top: 16px;
    padding: 18px 12px 12px 12px;
    font-weight: 700;
    font-size: 13px;
    color: {CAT['lavender']};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    padding: 2px 10px 3px 10px;
    background-color: {CAT['mantle']};
    border-radius: 4px;
}}
QPushButton {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    padding: 7px 16px;
    font-weight: 600;
    min-height: 24px;
}}
QPushButton:hover {{
    background-color: {CAT['surface1']};
    border-color: {CAT['lavender']};
}}
QPushButton:focus {{
    border: 2px solid {CAT['blue']};
}}
QPushButton:pressed {{
    background-color: {CAT['surface2']};
    padding-top: 8px;
    padding-bottom: 6px;
}}
QPushButton:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QPushButton#primaryBtn {{
    background-color: {CAT['blue']};
    color: {CAT['crust']};
    border: 1px solid {CAT['blue']};
    font-weight: 800;
    font-size: 14px;
    padding: 10px 24px;
}}
QPushButton#primaryBtn:hover {{
    background-color: {CAT['lavender']};
    border-color: {CAT['lavender']};
}}
QPushButton#primaryBtn:pressed {{
    background-color: {CAT['sapphire']};
    border-color: {CAT['sapphire']};
    padding-top: 11px;
    padding-bottom: 9px;
}}
QPushButton#primaryBtn:disabled {{
    background-color: {CAT['surface1']};
    color: {CAT['subtext1']};
    border-color: {CAT['surface1']};
}}
QPushButton#primaryBtn:focus {{
    border: 2px solid {CAT['text']};
}}
QPushButton#stopBtn {{
    background-color: {CAT['red']};
    color: {CAT['crust']};
    border: 1px solid {CAT['red']};
    font-weight: 800;
}}
QPushButton#stopBtn:hover {{
    background-color: {CAT['maroon']};
    border-color: {CAT['maroon']};
}}
QPushButton#stopBtn:pressed {{
    background-color: {CAT['surface2']};
}}
QPushButton#stopBtn:disabled {{
    background-color: {CAT['surface1']};
    color: {CAT['subtext1']};
    border: 1px solid {CAT['surface1']};
}}
QPushButton#miniBtn {{
    font-size: 11px;
    padding: 3px 10px;
    min-height: 18px;
}}
QPushButton#miniBtn:pressed {{
    background-color: {CAT['surface1']};
    border-color: {CAT['blue']};
}}
QPushButton#miniBtn:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QPushButton#secondaryBtn {{
    background-color: {CAT['mantle']};
    color: {CAT['subtext1']};
    border-color: {CAT['surface0']};
}}
QPushButton#secondaryBtn:hover {{
    color: {CAT['text']};
    background-color: {CAT['surface0']};
    border-color: {CAT['surface2']};
}}
QPushButton#secondaryBtn:pressed {{
    color: {CAT['text']};
    background-color: {CAT['surface1']};
    border-color: {CAT['blue']};
}}
QPushButton#secondaryBtn:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QPushButton#dangerBtn {{
    background-color: {CAT['mantle']};
    color: {CAT['red']};
    border-color: {CAT['surface1']};
}}
QPushButton#dangerBtn:hover {{
    background-color: {CAT['surface0']};
    border-color: {CAT['red']};
}}
QPushButton#dangerBtn:pressed {{
    background-color: {CAT['surface1']};
    border-color: {CAT['red']};
}}
QPushButton#dangerBtn:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QPushButton#topNavBtn, QToolButton#topNavBtn {{
    background-color: transparent;
    color: {CAT['subtext1']};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 9px;
    min-height: 24px;
    font-weight: 600;
}}
QPushButton#topNavBtn:hover, QToolButton#topNavBtn:hover {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border-color: {CAT['surface1']};
}}
QPushButton#topNavBtn:pressed, QToolButton#topNavBtn:pressed {{
    background-color: {CAT['surface1']};
    border-color: {CAT['blue']};
}}
QPushButton#topNavBtn:disabled, QToolButton#topNavBtn:disabled {{
    background-color: transparent;
    color: {CAT['overlay1']};
    border-color: transparent;
}}
QLineEdit {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['overlay0']};
    border-radius: 6px;
    padding: 7px 10px;
    selection-background-color: {CAT['blue']};
    selection-color: {CAT['crust']};
}}
QLineEdit:hover {{
    border-color: {CAT['surface2']};
}}
QLineEdit:focus {{
    border: 2px solid {CAT['blue']};
}}
QLineEdit[validationState="error"] {{
    border: 2px solid {CAT['red']};
    background-color: {CAT['mantle']};
}}
QComboBox {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['overlay0']};
    border-radius: 6px;
    padding: 7px 10px;
    min-width: 120px;
}}
QComboBox:hover {{
    border-color: {CAT['lavender']};
}}
QComboBox:focus {{
    border: 2px solid {CAT['blue']};
}}
QComboBox:on {{
    border: 2px solid {CAT['blue']};
    background-color: {CAT['surface1']};
}}
QComboBox::drop-down {{
    border: none;
    width: 24px;
}}
QComboBox QAbstractItemView {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface1']};
    selection-background-color: {CAT['surface1']};
    selection-color: {CAT['lavender']};
    outline: 0;
}}
QComboBox QAbstractItemView::item {{
    min-height: 28px;
    padding: 4px 8px;
}}
QComboBox QAbstractItemView::item:hover {{
    background-color: {CAT['surface1']};
}}
QComboBox QAbstractItemView::item:disabled {{
    color: {CAT['overlay2']};
    background-color: {CAT['surface0']};
}}
QSpinBox {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['overlay0']};
    border-radius: 6px;
    padding: 5px 8px;
}}
QSpinBox:focus {{
    border: 2px solid {CAT['blue']};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QSlider::groove:horizontal {{
    background: {CAT['surface0']};
    height: 6px;
    border-radius: 4px;
}}
QSlider::handle:horizontal {{
    background: {CAT['lavender']};
    width: 18px;
    height: 18px;
    margin: -6px 0;
    border-radius: 8px;
}}
QSlider::handle:horizontal:focus {{
    background: {CAT['blue']};
    border: 2px solid {CAT['text']};
}}
QSlider::handle:horizontal:hover {{
    background: {CAT['blue']};
}}
QSlider::handle:horizontal:disabled {{
    background: {CAT['surface2']};
}}
QSlider::sub-page:horizontal {{
    background: {CAT['blue']};
    border-radius: 4px;
}}
QProgressBar {{
    background-color: {CAT['surface0']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    text-align: center;
    color: {CAT['text']};
    font-weight: 600;
    min-height: 22px;
}}
QProgressBar::chunk {{
    background-color: {CAT['surface2']};
    border-radius: 6px;
}}
QProgressBar[tone="active"]::chunk {{
    background-color: {CAT['blue']};
}}
QProgressBar[tone="warning"]::chunk {{
    background-color: {CAT['yellow']};
}}
QProgressBar[tone="danger"]::chunk {{
    background-color: {CAT['red']};
}}
QProgressBar[tone="success"]::chunk {{
    background-color: {CAT['green']};
}}
QPlainTextEdit {{
    background-color: {CAT['crust']};
    color: {CAT['subtext0']};
    border: 1px solid {CAT['surface0']};
    border-radius: 6px;
    padding: 8px;
    font-family: 'Cascadia Code', 'Consolas', monospace;
    font-size: 12px;
    selection-background-color: {CAT['surface1']};
}}
QPlainTextEdit:focus {{
    border: 2px solid {CAT['blue']};
}}
QTableWidget {{
    background-color: {CAT['base']};
    alternate-background-color: {CAT['mantle']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
    gridline-color: {CAT['surface0']};
    selection-background-color: {CAT['blue']};
    selection-color: {CAT['crust']};
}}
QTableWidget:focus {{
    border: 2px solid {CAT['blue']};
}}
QTableWidget:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QTableWidget::item {{
    padding: 6px 8px;
    border: none;
}}
QTableWidget::item:hover {{
    background-color: {CAT['surface0']};
}}
QTableWidget::item:selected {{
    background-color: {CAT['blue']};
    color: {CAT['crust']};
}}
QTableWidget::item:selected:!active {{
    background-color: {CAT['surface2']};
    color: {CAT['text']};
}}
QHeaderView::section {{
    background-color: {CAT['surface0']};
    color: {CAT['subtext0']};
    border: none;
    border-right: 1px solid {CAT['surface1']};
    padding: 7px 8px;
    font-weight: 700;
}}
QCheckBox {{
    spacing: 8px;
    color: {CAT['text']};
}}
QCheckBox:hover {{
    color: {CAT['lavender']};
}}
QCheckBox:disabled {{
    color: {CAT['subtext1']};
}}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 2px solid {CAT['overlay2']};
    border-radius: 4px;
    background-color: {CAT['crust']};
}}
QCheckBox::indicator:hover, QCheckBox::indicator:focus {{
    border-color: {CAT['lavender']};
}}
QCheckBox::indicator:checked {{
    background-color: {CAT['blue']};
    border-color: {CAT['blue']};
}}
QCheckBox::indicator:disabled {{
    background-color: {CAT['base']};
    border-color: {CAT['overlay0']};
}}
QCheckBox::indicator:checked:disabled {{
    background-color: {CAT['overlay0']};
}}
QCheckBox:focus {{
    color: {CAT['lavender']};
}}
QLabel#dimLabel {{
    color: {CAT['overlay2']};
    font-size: 12px;
}}
QLabel#dialogHint {{
    color: {CAT['subtext0']};
    font-size: 12px;
}}
QFrame#dialogHeader {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['overlay0']};
    border-radius: 8px;
}}
QLabel#dialogEyebrow {{
    color: {CAT['blue']};
    font-size: 11px;
    font-weight: 800;
}}
QLabel#dialogTitle {{
    color: {CAT['text']};
    font-size: 18px;
    font-weight: 800;
}}
QLabel#dialogDescription {{
    color: {CAT['subtext0']};
    font-size: 12px;
}}
QLabel#dialogStatus {{
    color: {CAT['subtext1']};
    background-color: {CAT['mantle']};
    border-left: 3px solid {CAT['surface2']};
    border-radius: 4px;
    padding: 8px 10px;
    font-size: 12px;
}}
QLabel#dialogStatus[tone="active"] {{
    color: {CAT['blue']};
    border-left-color: {CAT['blue']};
}}
QLabel#dialogStatus[tone="success"] {{
    color: {CAT['green']};
    border-left-color: {CAT['green']};
}}
QLabel#dialogStatus[tone="warning"] {{
    color: {CAT['yellow']};
    border-left-color: {CAT['yellow']};
}}
QLabel#dialogStatus[tone="danger"] {{
    color: {CAT['red']};
    border-left-color: {CAT['red']};
}}
QLabel#emptyState {{
    color: {CAT['subtext1']};
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 12px;
}}
QLabel#noResults {{
    color: {CAT['subtext1']};
    background-color: {CAT['mantle']};
    border: 1px dashed {CAT['surface1']};
    border-radius: 6px;
    padding: 10px 12px;
    font-size: 12px;
}}
QLabel#statValue {{
    color: {CAT['text']};
    font-size: 18px;
    font-weight: 700;
}}
QLabel#statLabel {{
    color: {CAT['overlay2']};
    font-size: 11px;
    font-weight: 600;
}}
QFrame#actionBar, QFrame#statsFrame {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
}}
QFrame#actionBar {{
    border-color: {CAT['surface1']};
}}
QFrame#statCard {{
    background-color: {CAT['base']};
    border: 1px solid {CAT['surface0']};
    border-radius: 8px;
}}
QStatusBar {{
    background-color: {CAT['mantle']};
    color: {CAT['subtext0']};
    border-top: 1px solid {CAT['surface0']};
    font-size: 12px;
}}
QFrame#separator {{
    background-color: {CAT['surface1']};
    max-height: 1px;
}}
QScrollBar:vertical {{
    background: {CAT['mantle']};
    width: 10px;
    margin: 0;
    border-radius: 4px;
}}
QScrollBar::handle:vertical {{
    background: {CAT['surface2']};
    min-height: 30px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background: {CAT['overlay0']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
    background: none;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
}}
QScrollBar:horizontal {{
    background: {CAT['mantle']};
    height: 10px;
    margin: 0;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal {{
    background: {CAT['surface2']};
    min-width: 30px;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {CAT['overlay0']};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
    background: none;
}}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
}}
QToolButton {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    padding: 6px;
}}
QToolButton:hover {{
    background-color: {CAT['surface1']};
    border-color: {CAT['lavender']};
}}
QToolButton:focus {{
    border: 2px solid {CAT['blue']};
}}
QToolButton:disabled {{
    background-color: {CAT['crust']};
    color: {CAT['overlay2']};
    border-color: {CAT['surface0']};
}}
QToolButton#advancedToggle {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface0']};
    color: {CAT['subtext1']};
    font-weight: 700;
    padding: 9px 12px;
    text-align: left;
}}
QToolButton#advancedToggle:hover {{
    color: {CAT['text']};
    border-color: {CAT['surface2']};
}}
QToolButton#advancedToggle:checked {{
    color: {CAT['lavender']};
    background-color: {CAT['surface0']};
    border-color: {CAT['blue']};
}}
QToolButton#advancedToggle:pressed {{
    background-color: {CAT['surface1']};
    border-color: {CAT['blue']};
}}
QToolButton#activityToggle {{
    background-color: transparent;
    border: 1px solid transparent;
    padding: 5px;
}}
QToolButton#activityToggle:hover, QToolButton#activityToggle:focus {{
    background-color: {CAT['surface0']};
    border-color: {CAT['blue']};
}}
QToolButton::menu-indicator {{
    image: none;
}}
QMenu {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 20px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {CAT['surface1']};
    color: {CAT['lavender']};
}}
QMenu::item:disabled {{
    color: {CAT['overlay2']};
}}
QMenu::separator {{
    height: 1px;
    background-color: {CAT['surface1']};
    margin: 4px 8px;
}}
QSplitter::handle {{
    background-color: {CAT['surface0']};
    min-height: 4px;
    border-radius: 4px;
}}
QSplitter::handle:hover {{
    background-color: {CAT['blue']};
}}
QToolTip {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
    border: 1px solid {CAT['surface2']};
    border-radius: 4px;
    padding: 6px 8px;
}}
QFrame#navRail {{
    background-color: {CAT['crust']};
    border: none;
    border-right: 1px solid {CAT['surface1']};
}}
QFrame#navBrand {{
    background-color: transparent;
    border: none;
}}
QLabel#navBrandTitle {{
    color: {CAT['text']};
    font-size: 18px;
    font-weight: 800;
}}
QLabel#navVersion {{
    color: {CAT['blue']};
    font-size: 11px;
    font-weight: 700;
}}
QPushButton#navButton {{
    background-color: transparent;
    color: {CAT['subtext1']};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 10px 12px;
    text-align: left;
    min-height: 28px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#navButton:hover {{
    color: {CAT['text']};
    background-color: {CAT['surface0']};
    border-color: {CAT['surface1']};
}}
QPushButton#navButton[active="true"] {{
    color: {CAT['blue']};
    background-color: {CAT['surface0']};
    border-color: {CAT['blue']};
}}
QPushButton#navButton:focus {{
    border: 2px solid {CAT['blue']};
}}
QLabel#privacyLabel {{
    color: {CAT['text']};
    font-size: 12px;
    font-weight: 700;
}}
QLabel#privacyHint {{
    color: {CAT['overlay2']};
    font-size: 10px;
}}
QComboBox#navLocale {{
    background-color: {CAT['mantle']};
    border-color: {CAT['surface1']};
    min-width: 0;
}}
QFrame#pageHeader {{
    background-color: transparent;
    border: none;
}}
QWidget#workspacePage, QWidget#workspaceBody, QWidget#cardHeader {{
    background-color: transparent;
}}
QLabel#pageTitle {{
    color: {CAT['text']};
    font-size: 22px;
    font-weight: 800;
}}
QLabel#pageSubtitle {{
    color: {CAT['subtext0']};
    font-size: 12px;
}}
QPushButton#commandSearch {{
    background-color: transparent;
    color: {CAT['subtext0']};
    border: 1px solid {CAT['surface1']};
    border-radius: 6px;
    padding: 7px 12px;
    text-align: left;
    min-width: 220px;
}}
QPushButton#commandSearch:hover {{
    color: {CAT['text']};
    border-color: {CAT['blue']};
    background-color: {CAT['surface0']};
}}
QFrame#workspaceCard, QFrame#metricCard, QFrame#toolCard,
QFrame#detailCard, QFrame#quickStrip {{
    background-color: {CAT['mantle']};
    border: 1px solid {CAT['surface1']};
    border-radius: 8px;
}}
QFrame#toolCard:hover {{
    border-color: {CAT['surface2']};
    background-color: {CAT['surface0']};
}}
QFrame#metricCard[tone="success"] {{ border-color: {CAT['green']}; }}
QFrame#metricCard[tone="warning"] {{ border-color: {CAT['yellow']}; }}
QFrame#metricCard[tone="danger"] {{ border-color: {CAT['red']}; }}
QLabel#cardTitle {{
    color: {CAT['text']};
    font-size: 15px;
    font-weight: 800;
}}
QLabel#cardSubtitle {{
    color: {CAT['subtext0']};
    font-size: 11px;
}}
QLabel#metricValue {{
    color: {CAT['text']};
    font-size: 24px;
    font-weight: 800;
}}
QLabel#metricLabel {{
    color: {CAT['subtext0']};
    font-size: 11px;
    font-weight: 600;
}}
QLabel#statusBadge {{
    color: {CAT['subtext1']};
    background-color: {CAT['surface0']};
    border: 1px solid {CAT['surface1']};
    border-radius: 4px;
    padding: 4px 7px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel#statusBadge[tone="success"] {{ color: {CAT['green']}; border-color: {CAT['green']}; }}
QLabel#statusBadge[tone="warning"] {{ color: {CAT['yellow']}; border-color: {CAT['yellow']}; }}
QLabel#statusBadge[tone="danger"] {{ color: {CAT['red']}; border-color: {CAT['red']}; }}
QLabel#detailKey {{
    color: {CAT['subtext0']};
    font-size: 11px;
}}
QLabel#detailValue {{
    color: {CAT['text']};
    font-size: 12px;
    font-weight: 600;
}}
QFrame#notice {{
    background-color: {CAT['surface0']};
    border: 1px solid {CAT['blue']};
    border-radius: 8px;
}}
QLabel#noticeText {{
    color: {CAT['text']};
    font-weight: 600;
}}
QFrame#convertDock {{
    background-color: {CAT['crust']};
    border: 1px solid {CAT['surface1']};
    border-radius: 8px;
}}
QGroupBox#workflowCard {{
    border-color: {CAT['surface1']};
    border-radius: 8px;
}}
QTableWidget::item:selected {{
    background-color: {CAT['surface1']};
    color: {CAT['text']};
}}
QTableWidget::item:selected:!active {{
    background-color: {CAT['surface0']};
    color: {CAT['text']};
}}
"""

WCAG_AA_NORMAL_TEXT_CONTRAST = 4.5
ALLOWED_RADIUS_PX = (0, 4, 6, 8, 10, 12)
STYLESHEET_READABLE_PAIRS = (
    ("QWidget", "text", "base"),
    ("QLabel#appTitle", "text", "mantle"),
    ("QLabel#appVersion", "overlay2", "mantle"),
    ("QLabel#appSubtitle", "subtext0", "mantle"),
    ("QLabel#workflowState", "lavender", "surface0"),
    ("QLabel#workflowState[tone=\"active\"]", "blue", "surface0"),
    ("QLabel#workflowState[tone=\"success\"]", "green", "mantle"),
    ("QLabel#workflowState[tone=\"warning\"]", "yellow", "surface0"),
    ("QLabel#workflowState[tone=\"danger\"]", "red", "surface0"),
    ("QLabel#fieldLabel", "subtext1", "base"),
    ("QGroupBox", "lavender", "mantle"),
    ("QPushButton", "text", "surface0"),
    ("QPushButton:disabled", "overlay2", "crust"),
    ("QPushButton#primaryBtn", "crust", "blue"),
    ("QPushButton#primaryBtn:disabled", "subtext1", "surface1"),
    ("QPushButton#stopBtn", "crust", "red"),
    ("QPushButton#stopBtn:disabled", "subtext1", "surface1"),
    ("QPushButton#secondaryBtn", "subtext1", "mantle"),
    ("QPushButton#dangerBtn", "red", "mantle"),
    ("QLabel#noticeText", "text", "surface0"),
    ("QLineEdit", "text", "surface0"),
    ("QComboBox", "text", "surface0"),
    ("QSpinBox", "text", "surface0"),
    ("QLineEdit/QComboBox/QSpinBox:disabled", "overlay2", "crust"),
    ("QProgressBar", "text", "surface0"),
    ("QPlainTextEdit", "subtext0", "crust"),
    ("QTableWidget", "text", "base"),
    ("QHeaderView::section", "subtext0", "surface0"),
    ("QCheckBox", "text", "base"),
    ("QCheckBox:disabled", "subtext1", "base"),
    ("QLabel#dimLabel", "overlay2", "base"),
    ("QLabel#dialogHint", "subtext0", "base"),
    ("QLabel#dialogTitle", "text", "mantle"),
    ("QLabel#dialogDescription", "subtext0", "mantle"),
    ("QLabel#dialogStatus", "subtext1", "mantle"),
    ("QLabel#emptyState", "subtext1", "mantle"),
    ("QLabel#noResults", "subtext1", "mantle"),
    ("QLabel#statValue", "text", "base"),
    ("QLabel#statLabel", "overlay2", "base"),
    ("QStatusBar", "subtext0", "mantle"),
    ("QToolButton", "text", "surface0"),
    ("QToolButton:disabled", "overlay2", "crust"),
    ("QToolButton#advancedToggle", "subtext1", "mantle"),
    ("QMenu", "text", "surface0"),
    ("QMenu::item:selected", "lavender", "surface1"),
    ("QToolTip", "text", "surface0"),
)
STYLESHEET_FOCUS_SELECTORS = (
    "QPushButton:focus",
    "QLineEdit:focus",
    "QComboBox:focus",
    "QSpinBox:focus",
    "QSlider::handle:horizontal:focus",
    "QPlainTextEdit:focus",
    "QTableWidget:focus",
    "QCheckBox:focus",
    "QToolButton:focus",
)


# ── Supported Input Formats ───────────────────────────────────────────────────

# Always available (pillow-heif plugin)
HEIC_EXTS = {".heic", ".heif", ".hif"}
AVIF_EXTS = {".avif"}

# Always available (Pillow built-in)
JPEG_EXTS  = {".jpg", ".jpeg", ".jpe", ".jfif"}
PNG_EXTS   = {".png"}
WEBP_EXTS  = {".webp"}
TIFF_EXTS  = {".tif", ".tiff"}
BMP_EXTS   = {".bmp"}
JP2_EXTS   = {".jp2", ".j2k", ".jpx", ".j2c", ".jpc"}
ICO_EXTS   = {".ico", ".cur"}
GIF_EXTS   = {".gif"}

# Conditional on optional deps
JXL_EXTS = {".jxl"}
RAW_EXTS = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf"}
SVG_EXTS = {".svg", ".svgz"}
PDF_EXTS = {".pdf"}
QOI_EXTS = {".qoi"}

# Family name -> (extension set, availability flag)
FORMAT_FAMILIES = {
    "JPEG":        (JPEG_EXTS, True),
    "PNG":         (PNG_EXTS, True),
    "HEIC/HEIF":   (HEIC_EXTS, True),
    "AVIF":        (AVIF_EXTS, True),
    "WebP":        (WEBP_EXTS, True),
    "TIFF":        (TIFF_EXTS, True),
    "BMP":         (BMP_EXTS, True),
    "JPEG 2000":   (JP2_EXTS, True),
    "ICO/CUR":     (ICO_EXTS, True),
    "GIF":         (GIF_EXTS, True),
    "JPEG XL":     (JXL_EXTS, HAS_JXL),
    "Camera RAW":  (RAW_EXTS, HAS_RAWPY),
    "QOI":         (QOI_EXTS, True),
    "SVG":         (SVG_EXTS, HAS_RESVG),
    "PDF":         (PDF_EXTS, HAS_PDFIUM),
}
# What to install for a family whose package is missing.
MISSING_DECODER_HINTS = {
    "JPEG XL": "pip install pillow-jxl-plugin",
    "Camera RAW": "pip install rawpy",
    "SVG": "pip install resvg-py",
    "PDF": "pip install pypdfium2",
}


def _missing_decoders() -> dict[str, str]:
    """Extension -> "Family (pip install ...)" for each family that can't be read without an add-on."""
    return {
        ext: f"{name} ({MISSING_DECODER_HINTS[name]})"
        for name, (exts, available) in FORMAT_FAMILIES.items()
        if not available and name in MISSING_DECODER_HINTS
        for ext in exts
    }


def _missing_note(missing: dict[str, int]) -> str:
    """One line about the files a scan left out because an add-on is missing."""
    count = sum(missing.values())
    parts = ", ".join(f"{number} {hint}" for hint, number in sorted(missing.items()))
    return f"Left out {count} file{'s' if count != 1 else ''} that need{'s' if count == 1 else ''} an add-on: {parts}"


# The types each extension may hold. Pillow goes by the content alone, so a file
# named .jpg could reach any decoder it has, EPS with Ghostscript included.
TYPES_BY_EXTENSION = {
    **dict.fromkeys(JPEG_EXTS, ("JPEG",)),
    **dict.fromkeys(PNG_EXTS, ("PNG",)),
    **dict.fromkeys(WEBP_EXTS, ("WEBP",)),
    **dict.fromkeys(TIFF_EXTS | RAW_EXTS, ("TIFF",)),
    **dict.fromkeys(BMP_EXTS, ("BMP",)),
    **dict.fromkeys(JP2_EXTS, ("JPEG2000",)),
    **dict.fromkeys(ICO_EXTS, ("ICO", "CUR")),
    **dict.fromkeys(GIF_EXTS, ("GIF",)),
    **dict.fromkeys(JXL_EXTS, ("JXL",)),
    **dict.fromkeys(QOI_EXTS, ("QOI",)),
    # Both are HEIF containers, and programs mix up the names.
    **dict.fromkeys(HEIC_EXTS, ("HEIF", "AVIF")),
    **dict.fromkeys(AVIF_EXTS, ("AVIF", "HEIF")),
}
# Where a type has its signature, for error messages.
CONTENT_SIGNATURES = (
    (0, b"\xff\xd8\xff", "JPEG", ".jpg"), (0, b"\x89PNG", "PNG", ".png"),
    (8, b"WEBP", "WebP", ".webp"), (0, b"II*\0", "TIFF", ".tif"), (0, b"MM\0*", "TIFF", ".tif"),
    (0, b"II+\0", "TIFF", ".tif"), (0, b"MM\0+", "TIFF", ".tif"), (0, b"BM", "BMP", ".bmp"),
    (4, b"jP  ", "JPEG 2000", ".jp2"), (0, b"\xff\x4f\xff\x51", "JPEG 2000", ".j2k"),
    # Not cursors: a TGA picture starts with the same bytes.
    (0, b"\0\0\1\0", "icon", ".ico"),
    (4, b"JXL ", "JPEG XL", ".jxl"), (0, b"\xff\x0a", "JPEG XL", ".jxl"), (0, b"qoif", "QOI", ".qoi"),
    (4, b"ftypavi", "AVIF", ".avif"), (4, b"ftyphe", "HEIC", ".heic"),
    (4, b"ftypmif1", "HEIC", ".heic"), (4, b"ftypmsf1", "HEIC", ".heic"),
    (4, b"ftyp", "video", ""), (0, b"GIF8", "GIF", ".gif"), (0, b"%PDF", "PDF", ""),
    (0, b"%!PS", "PostScript", ""), (0, b"\xc5\xd0\xd3\xc6", "EPS", ""), (0, b"8BPS", "Photoshop", ""),
)


def _types_for(ending: str) -> tuple[str, ...]:
    """The Pillow formats a file with this extension may be opened as."""
    if known := TYPES_BY_EXTENSION.get(ending):
        return known
    # Watermark pictures and what plugins write.
    Image.init()
    other = Image.registered_extensions().get(ending)
    if other:
        return ("JPEG",) if other == "MPO" else (other,)
    return tuple(dict.fromkeys(name for names in TYPES_BY_EXTENSION.values() for name in names))


def _open_picture(source, types: tuple[str, ...] | None = None) -> Image.Image:
    """Open a picture, but only as a type its name stands for. Every open goes through here."""
    ending = "" if types else Path(source).suffix.lower()
    types = types or _types_for(ending)
    Image.init()
    names = [name for name in types if name in Image.OPEN and name != "EPS"]
    if not names and ending not in TYPES_BY_EXTENSION:
        raise UnidentifiedImageError(f"{ending} pictures aren't supported")
    try:
        return Image.open(source, formats=names)
    except UnidentifiedImageError:
        if not ending:
            raise
        with open(source, "rb") as fp:
            head = fp.read(32)
        if not head:
            raise UnidentifiedImageError("the file is empty") from None
        name, right = next(
            ((name, right) for at, sign, name, right in CONTENT_SIGNATURES if head.startswith(sign, at)),
            ("", ""))
        if right and set(_types_for(right)) & set(types):
            raise  # the right type, but damaged
        kind = f"{'an' if name[:1] in ('A', 'E', 'i', 'I') else 'a'} {name} file"
        # Saved under the wrong name, often by a browser or a phone. It opens
        # with that one type's decoder, never with whatever Pillow would guess.
        usable = [name for name in _types_for(right) if name in Image.OPEN] if right else []
        if usable:
            try:
                picture = Image.open(source, formats=usable)
            except UnidentifiedImageError:
                pass
            else:
                picture.info["content_note"] = f"{Path(source).name} is {kind}"
                return picture
        text = f"content doesn't match {ending}"
        if name:
            text += f": it's {kind}"
        if right:
            text += f". Rename it to {right} to convert it"
        raise UnidentifiedImageError(text) from None


def get_format_families() -> dict[str, tuple[set[str], bool]]:
    families = {name: (set(exts), available) for name, (exts, available) in FORMAT_FAMILIES.items()}
    if PLUGIN_DECODERS:
        families["Plugins"] = (set(PLUGIN_DECODERS), True)
    return families


def get_supported_extensions() -> set[str]:
    """Return all input extensions we can currently decode."""
    exts = (JPEG_EXTS | PNG_EXTS | HEIC_EXTS | AVIF_EXTS | WEBP_EXTS | TIFF_EXTS | BMP_EXTS | JP2_EXTS
            | ICO_EXTS | GIF_EXTS | QOI_EXTS)
    if HAS_JXL:
        exts |= JXL_EXTS
    if HAS_RAWPY:
        exts |= RAW_EXTS
    if HAS_RESVG:
        exts |= SVG_EXTS
    if HAS_PDFIUM:
        exts |= PDF_EXTS
    exts |= set(PLUGIN_DECODERS)
    return exts


def get_format_support_summary() -> str:
    """Human-readable list of supported format families."""
    families = ["JPEG", "PNG", "HEIC/HEIF", "AVIF", "WebP", "TIFF", "BMP", "JPEG 2000", "ICO/CUR", "GIF"]
    families.append("QOI")
    if HAS_JXL:
        families.append("JPEG XL")
    if HAS_RAWPY:
        families.append("Camera RAW")
    if HAS_RESVG:
        families.append("SVG")
    if HAS_PDFIUM:
        families.append("PDF")
    if plugin_summary := get_plugin_capability_summary():
        families.append(plugin_summary)
    return ", ".join(families)


# ── Data ──────────────────────────────────────────────────────────────────────

@dataclass
class ConvertResult:
    src: Path
    dst: Path | None = None
    success: bool = False
    skipped: bool = False
    error: str = ""
    error_code: int | None = None
    size_before: int = 0
    size_after: int = 0
    elapsed: float = 0.0
    format: str | None = None
    backend: str | None = None
    dimensions_in: tuple[int, int] | None = None
    dimensions_out: tuple[int, int] | None = None
    src_deleted: bool = False
    src_replaced: bool = False              # output took the source's own name
    src_trash_path: Path | None = None      # where the original went
    src_kept_reason: str = ""               # why an in-place run kept the original
    written: list[Path] = field(default_factory=list)  # every file this conversion created
    warnings: list[str] = field(default_factory=list)
    metadata_report: dict = field(default_factory=dict)

@dataclass
class ScanResult:
    files: list[Path] = field(default_factory=list)
    total_size: int = 0
    elapsed: float = 0.0
    missing: dict[str, int] = field(default_factory=dict)  # "PDF (pip install ...)": files left out


@dataclass(frozen=True)
class DecodeResourcePolicy:
    """Bounds applied before and during materializing decoded image pixels."""

    max_pixels: int = DEFAULT_MAX_PIXELS
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES
    max_frames: int = DEFAULT_MAX_FRAMES
    max_decode_seconds: float = DEFAULT_MAX_DECODE_SECONDS
    render_dpi: float = 0.0  # SVG and PDF; 0 means each one's default


class DecodeResourceLimitError(ValueError):
    """Raised when an input exceeds the configured decode resource budget."""

    error_code = ERROR_CODE_RESOURCE_LIMIT


@dataclass
class ConvertOptions:
    """Validated conversion-options boundary.

    Every execution surface (GUI, CLI, watch, presets) builds one of these.
    ``convert_file()`` accepts it directly. Adding a field here without
    wiring it through every surface will break the parity test.
    """
    fmt: str = "auto"
    jpeg_quality: int = 92
    preserve_metadata: bool = True
    preserve_structure: bool = False
    base_dir: Path | None = None
    in_place: bool = False
    skip_existing: bool = False
    resize_mode: str = "none"
    resize_value: int = 1920
    prefix: str = ""
    suffix: str = ""
    lossless_webp: bool = False
    progressive_jpeg: bool = False
    jpegli: bool = False
    chroma_subsampling: bool = False
    convert_to_srgb: bool = False
    tiff_compression: str = "none"
    png_compress_level: int = 6
    use_exiftool: bool = True
    name_template: str | None = None
    only_if_smaller_pct: float | None = None
    dpi: tuple[int, int] | None = None
    icc_override: str | None = None
    emit_xmp_sidecar: bool = False
    recompress_lossless: bool = False
    quality_mode: tuple[str, float] | None = None
    watermark: str | None = None
    canvas: tuple[int, int] | None = None
    canvas_bg: str = "transparent"
    background: str = "white"
    tone_map: str = "none"
    avif_speed: int = 6
    avif_codec: str = "auto"
    png_lossy: bool = False
    backend: str = "pillow"
    cpu_priority: str = "normal"
    max_pixels: int = DEFAULT_MAX_PIXELS
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES
    max_frames: int = DEFAULT_MAX_FRAMES
    max_decode_seconds: float = DEFAULT_MAX_DECODE_SECONDS
    render_dpi: float = 0.0  # SVG and PDF; 0 means each one's default
    keep_dates: bool = True  # the original's modified (and on Windows, created) time
    journal_batch_id: str | None = field(default=None, repr=False, compare=False)
    journal_output_root: Path | None = field(default=None, repr=False, compare=False)
    # Called with the finished temp file right before it gets its real name.
    before_publish: Callable[[Path], None] | None = field(default=None, repr=False, compare=False)
    strip_fields: frozenset[str] = field(default_factory=frozenset)
    # Editing layer (folded in from ImageForge) — per-image adjustments/effects.
    brightness: int = 0
    contrast: int = 0
    saturation: int = 0
    sharpness: int = 0
    blur: float = 0.0
    hue: int = 0
    grayscale: bool = False
    sepia: bool = False
    invert: bool = False
    vignette: int = 0
    grain: int = 0
    tint: str | None = None
    border_width: int = 0
    border_color: str = "#ffffff"


def _validate_decode_resource_policy(policy: DecodeResourcePolicy) -> DecodeResourcePolicy:
    """Validate and normalize a decode policy at the execution boundary."""
    try:
        max_pixels = int(policy.max_pixels)
        max_decoded_bytes = int(policy.max_decoded_bytes)
        max_frames = int(policy.max_frames)
        max_decode_seconds = float(policy.max_decode_seconds)
        render_dpi = float(policy.render_dpi)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid decode resource policy: {exc}") from exc
    if max_pixels <= 0:
        raise ValueError("max_pixels must be greater than 0")
    if max_decoded_bytes <= 0:
        raise ValueError("max_decoded_bytes must be greater than 0")
    if max_frames <= 0:
        raise ValueError("max_frames must be greater than 0")
    if not math.isfinite(max_decode_seconds) or max_decode_seconds < 0:
        raise ValueError("max_decode_seconds must be 0 or greater")
    if not math.isfinite(render_dpi) or not 0 <= render_dpi <= MAX_RENDER_DPI:
        raise ValueError(f"render_dpi must be between 0 and {MAX_RENDER_DPI}")
    return DecodeResourcePolicy(
        max_pixels=max_pixels,
        max_decoded_bytes=max_decoded_bytes,
        max_frames=max_frames,
        max_decode_seconds=max_decode_seconds,
        render_dpi=render_dpi,
    )


def _resource_policy_from_options(opts: ConvertOptions | None) -> DecodeResourcePolicy:
    """Build the policy used by every source-decoding path."""
    if opts is None:
        return DecodeResourcePolicy()
    return _validate_decode_resource_policy(DecodeResourcePolicy(
        max_pixels=opts.max_pixels,
        max_decoded_bytes=opts.max_decoded_bytes,
        max_frames=opts.max_frames,
        max_decode_seconds=opts.max_decode_seconds,
        render_dpi=opts.render_dpi,
    ))


def _mode_bytes_per_pixel(mode: str, bands: int = 0) -> int:
    """Return a conservative decoded byte estimate for a Pillow image mode."""
    known = {
        "1": 1,
        "L": 1,
        "P": 1,
        "LA": 2,
        "RGB": 3,
        "RGBA": 4,
        "CMYK": 4,
        "YCbCr": 3,
        "LAB": 3,
        "HSV": 3,
        "I;16": 2,
        "I;16L": 2,
        "I;16B": 2,
        "I": 4,
        "F": 4,
    }
    if mode in known:
        return known[mode]
    return max(1, int(bands or 0)) * 4


def _estimated_decoded_bytes(
    size: tuple[int, int], mode: str = "RGB", frames: int = 1, bands: int = 0,
) -> int:
    """Estimate materialized pixel bytes without decoding the source."""
    width, height = (int(size[0]), int(size[1]))
    return width * height * _mode_bytes_per_pixel(mode, bands) * max(1, int(frames))


def _check_decode_resource_budget(
    size: tuple[int, int],
    mode: str,
    frames: int,
    policy: DecodeResourcePolicy,
    started_at: float | None = None,
    *,
    include_all_frames: bool = False,
    bands: int = 0,
) -> None:
    """Raise a stable error before an input can exceed its decode budget."""
    width, height = (int(size[0]), int(size[1]))
    pixels = width * height
    if pixels > policy.max_pixels:
        raise DecodeResourceLimitError(
            f"max-pixels exceeded: {width}x{height} = {pixels:,} pixels "
            f"(limit {policy.max_pixels:,})"
        )
    if frames > policy.max_frames:
        raise DecodeResourceLimitError(
            f"max-frames exceeded: {frames} frames (limit {policy.max_frames})"
        )
    estimated = _estimated_decoded_bytes(
        (width, height), mode, frames if include_all_frames else 1, bands,
    )
    if estimated > policy.max_decoded_bytes:
        scope = "all frames" if include_all_frames and frames > 1 else "one frame"
        raise DecodeResourceLimitError(
            f"max-decoded-bytes exceeded: estimated {estimated:,} bytes for {scope} "
            f"(limit {policy.max_decoded_bytes:,})"
        )
    if (
        started_at is not None
        and policy.max_decode_seconds > 0
        and time.perf_counter() - started_at > policy.max_decode_seconds
    ):
        elapsed = time.perf_counter() - started_at
        raise DecodeResourceLimitError(
            f"max-decode-seconds exceeded: {elapsed:.3f}s "
            f"(limit {policy.max_decode_seconds:.3f}s)"
        )


def _enforce_decode_resource_policy(
    img,
    policy: DecodeResourcePolicy | None = None,
    *,
    started_at: float | None = None,
    load: bool = False,
    include_all_frames: bool = False,
) -> None:
    """Check a decoder result before and after materializing its pixels."""
    policy = _validate_decode_resource_policy(policy or DecodeResourcePolicy())
    size = getattr(img, "size", None)
    if not size or len(size) < 2:
        return
    mode = str(getattr(img, "mode", "RGB") or "RGB")
    try:
        bands = len(img.getbands())
    except (AttributeError, TypeError):
        bands = 0
    try:
        frames = max(1, int(getattr(img, "n_frames", 1) or 1))
    except (TypeError, ValueError, AttributeError):
        frames = 1
    _check_decode_resource_budget(
        (int(size[0]), int(size[1])), mode, frames, policy, started_at,
        include_all_frames=include_all_frames,
        bands=bands,
    )
    if load:
        loader = getattr(img, "load", None)
        if callable(loader):
            loader()
        _check_decode_resource_budget(
            (int(size[0]), int(size[1])), mode, frames, policy, started_at,
            include_all_frames=include_all_frames,
        )


def _jxl_codestream_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from the SizeHeader that follows a codestream's FF 0A."""
    if len(data) < 11 or data[:2] != b"\xff\x0a":
        return None
    bits, at = int.from_bytes(data[2:11], "little"), 0

    def take(count: int) -> int:
        nonlocal at
        value = (bits >> at) & ((1 << count) - 1)
        at += count
        return value

    def u32() -> int:
        return take((9, 13, 18, 30)[take(2)]) + 1

    small = take(1)
    height = (take(5) + 1) * 8 if small else u32()
    ratio = take(3)
    if ratio == 0:
        width = (take(5) + 1) * 8 if small else u32()
    else:
        num, den = ((1, 1), (12, 10), (4, 3), (3, 2), (16, 9), (5, 4), (2, 1))[ratio - 1]
        width = height * num // den
    return width, height


def _declared_size(src) -> tuple[int, int] | None:
    """The size a JPEG XL or WebP file says it has, read without decoding it.

    Both decoders allocate the whole picture as they open it, so this is the
    only point where an oversized file can be refused cheaply.
    """
    try:
        with open(src, "rb") as fp:
            head = fp.read(32)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
                kind = head[12:16]
                if kind == b"VP8X":
                    return (1 + int.from_bytes(head[24:27], "little"),
                            1 + int.from_bytes(head[27:30], "little"))
                if kind == b"VP8L" and head[20] == 0x2F:
                    packed = int.from_bytes(head[21:25], "little")
                    return 1 + (packed & 0x3FFF), 1 + ((packed >> 14) & 0x3FFF)
                if kind == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
                    return (int.from_bytes(head[26:28], "little") & 0x3FFF,
                            int.from_bytes(head[28:30], "little") & 0x3FFF)
                return None
            if head[:2] == b"\xff\x0a":
                return _jxl_codestream_size(head)
            if head[:12] != b"\0\0\0\x0cJXL \r\n\x87\n":
                return None
            at = 12
            for _ in range(64):
                fp.seek(at)
                box = fp.read(16)
                if len(box) < 8:
                    return None
                size, kind, header = int.from_bytes(box[:4], "big"), box[4:8], 8
                if size == 1:
                    size, header = int.from_bytes(box[8:16], "big"), 16
                if kind in (b"jxlc", b"jxlp"):
                    # A jxlp box starts with its 4-byte sequence number.
                    fp.seek(at + header + (4 if kind == b"jxlp" else 0))
                    return _jxl_codestream_size(fp.read(16))
                if size < header:
                    return None
                at += size
    except OSError:
        return None
    return None


def _jxl_boxes(src) -> list[tuple[bytes, int, int]]:
    """(kind, body offset, body length) for each top-level box of a JPEG XL container."""
    boxes = []
    try:
        with open(src, "rb") as fp:
            if fp.read(12) != b"\0\0\0\x0cJXL \r\n\x87\n":
                return boxes  # a bare codestream has no boxes
            end = fp.seek(0, os.SEEK_END)
            at = 12
            for _ in range(256):
                fp.seek(at)
                box = fp.read(16)
                if len(box) < 8:
                    break
                size, kind, header = int.from_bytes(box[:4], "big"), box[4:8], 8
                if size == 1:
                    size, header = int.from_bytes(box[8:16], "big"), 16
                elif size == 0:
                    size = end - at
                if size < header:
                    break
                boxes.append((kind, at + header, size - header))
                at += size
    except OSError:
        pass
    return boxes


def _jxl_xmp(src) -> tuple[bytes | None, bool]:
    """The XMP packet in a JPEG XL file's container, which pillow-jxl-plugin doesn't hand over.

    Returns (packet, False) for a plain ``xml `` box. A Brotli-compressed one
    (a ``brob`` box) can't be unpacked without another library, so that gives
    (None, True) and the caller says the packet wasn't copied.
    """
    packed = False
    try:
        with open(src, "rb") as fp:
            for kind, start, length in _jxl_boxes(src):
                if kind == b"xml " and length <= 16 * 1024 * 1024:
                    fp.seek(start)
                    return fp.read(length) or None, False
                if kind == b"brob":
                    fp.seek(start)
                    packed = packed or fp.read(4) == b"xml "
    except OSError:
        pass
    return None, packed


def _jxl_holds_jpeg(src) -> bool:
    """Whether a JPEG XL file carries what it takes to rebuild the JPEG it was made from."""
    return any(kind == b"jbrd" for kind, _start, _length in _jxl_boxes(src))


def _check_declared_size(src: Path, policy: DecodeResourcePolicy, started_at: float | None = None) -> None:
    """Refuse a JPEG XL or WebP file that's too big before anything decodes it."""
    if Path(src).suffix.lower() in JXL_EXTS | WEBP_EXTS and (size := _declared_size(src)):
        _check_decode_resource_budget(size, "RGB", 1, policy, started_at)


def _webp_frame_count(src: Path) -> int | None:
    """Count an animated WebP's frames from its chunk list, or None if it isn't WebP."""
    try:
        with open(src, "rb") as fp:
            head = fp.read(21)
            if head[:4] != b"RIFF" or head[8:12] != b"WEBP":
                return None
            if head[12:16] != b"VP8X" or not head[20] & 0x02:
                return 1
            end = 8 + int.from_bytes(head[4:8], "little")
            at, frames = 12, 0
            while at + 8 <= end:
                fp.seek(at)
                chunk = fp.read(8)
                if len(chunk) < 8:
                    break
                frames += chunk[:4] == b"ANMF"
                size = int.from_bytes(chunk[4:8], "little")
                at += 8 + size + (size & 1)
            return max(1, frames)
    except OSError:
        return None


def _probe_input_resource_policy(src: Path, policy: DecodeResourcePolicy) -> None:
    """Probe dimensions/frames for a backend that does not use Pillow pixels."""
    started_at = time.perf_counter()
    suffix = src.suffix.lower()
    if suffix in RAW_EXTS and HAS_RAWPY:
        raw = None
        try:
            raw = rawpy.imread(str(src))
            width = height = None
            sizes = getattr(raw, "sizes", None)
            if sizes is not None:
                width = getattr(sizes, "width", None)
                height = getattr(sizes, "height", None)
            if not width or not height:
                raw_shape = getattr(getattr(raw, "raw_image", None), "shape", ())
                if len(raw_shape) >= 2:
                    height, width = raw_shape[:2]
            if not width or not height:
                raise ValueError("RAW decoder did not expose source dimensions")
            _check_decode_resource_budget(
                (int(width), int(height)), "RGB", 1, policy, started_at,
            )
        finally:
            if raw is not None:
                raw.close()
        return

    _check_declared_size(src, policy, started_at)
    with _open_picture(src) as img:
        _enforce_decode_resource_policy(
            img, policy, started_at=started_at, include_all_frames=True,
        )


def _same_resolved_path(left: Path, right: Path) -> bool:
    """Best-effort equality for paths that may not exist yet."""
    try:
        if left.resolve(strict=False) == right.resolve(strict=False):
            return True
    except OSError:
        if left.absolute() == right.absolute():
            return True
    try:
        # Catches short names, mapped drives and case-insensitive volumes.
        return os.path.samefile(left, right)
    except OSError:
        return False


# ── Publishing finished files ────────────────────────────────────────────────
# Every conversion writes to a temp file in the target folder. Only a finished,
# checked file gets a real name, and only then does an in-place source move to
# the Recycle Bin.

TEMP_MARKER = ".imgconverter.tmp"
TRASH_NAME = "Recycle Bin" if sys.platform == "win32" else "Trash"
SOURCE_CHANGED = "it changed during the conversion"
_PAGE_SUFFIX = re.compile(r"^(?P<stem>.+)(?P<page>\.\d+)$")


def _is_temp_output(path: Path) -> bool:
    """True for files a conversion is still writing (or left behind in a crash)."""
    return any(TEMP_MARKER in part for part in Path(path).parts)


def _new_temp_output(folder: Path, ext: str) -> Path:
    """Create an empty temp file with the permissions a normal new file gets.

    ``tempfile`` makes private ones, and a finished file would keep that.
    """
    while True:
        path = folder / f"{secrets.token_hex(6)}{TEMP_MARKER}{ext}"
        if _claim_name(path):
            return path


def _new_temp_folder(folder: Path) -> Path:
    path = folder / f"{secrets.token_hex(6)}{TEMP_MARKER}"
    path.mkdir()
    return path


def _discard_temp_output(temp: Path | None) -> None:
    """Remove a temp file or folder, and whatever ExifTool left beside it."""
    if temp is None:
        return
    if temp.is_dir():
        shutil.rmtree(temp, ignore_errors=True)
        return
    for leftover in (
        temp,
        temp.with_name(temp.name + "_original"),
        temp.with_name(temp.name + "_exiftool_tmp"),
    ):
        try:
            leftover.unlink(missing_ok=True)
        except OSError as exc:
            _diag_log(f"temp file left behind: {leftover.name}: {exc}", level="WARNING")


def _flush_to_disk(path: Path) -> None:
    """Get a finished file onto the disk before anything happens to its source."""
    with open(path, "r+b") as fp:
        os.fsync(fp.fileno())


def _claim_name(path: Path) -> bool:
    """Take a file name with an exclusive create. False when it's already in use."""
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
    except FileExistsError:
        return False
    except PermissionError:
        if path.exists():  # Windows says this for a folder with that name
            return False
        raise
    return True


def _retry_while_locked(action) -> None:
    """A virus scanner can hold a new file open for a moment on Windows."""
    for delay in (0.05, 0.1, 0.2, 0.4, None):
        try:
            action()
            return
        except PermissionError:
            if os.name != "nt" or delay is None:
                raise
            time.sleep(delay)


def _publish_as(temp: Path, path: Path) -> bool:
    """Give a finished temp file its real name. False when the name is in use.

    It's a single step on the disk, so a crash can't leave an empty file with
    that name.
    """
    if os.name == "nt":
        try:
            _retry_while_locked(lambda: os.rename(temp, path))  # never overwrites on Windows
        except FileExistsError:
            return False
        return True
    try:
        os.link(temp, path)
    except FileExistsError:
        return False
    except OSError:
        # FAT drives and some network shares have no hard links.
        if not _claim_name(path):
            return False
        try:
            os.replace(temp, path)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return True
    os.unlink(temp)
    return True


def _publish_output(temp: Path, wanted: Path) -> Path:
    """Give a finished temp file its real name, never overwriting another file.

    Two workers that want the same name can't both get it, so the second one
    takes the next free number.
    """
    number = 0
    while True:
        candidate = (
            wanted.with_name(f"{wanted.stem}_{number}{wanted.suffix}") if number else wanted
        )
        number += 1
        if _publish_as(temp, candidate):
            return candidate


def _publish_frames(frames: list[tuple[Path, Path]]) -> list[Path]:
    """Publish (temp, wanted) pairs as one set.

    When any name is taken the whole set moves on together ("scan_1.001.jpg"),
    so pages from two runs never mix.
    """
    def numbered(wanted: Path, number: int) -> Path:
        if not number:
            return wanted
        page = _PAGE_SUFFIX.match(wanted.stem)
        stem = (
            f"{page['stem']}_{number}{page['page']}" if page else f"{wanted.stem}_{number}"
        )
        return wanted.with_name(stem + wanted.suffix)

    if len({str(wanted).casefold() for _temp, wanted in frames}) != len(frames):
        raise RuntimeError("two frames would get the same file name")
    number = 0
    while True:
        names = [numbered(wanted, number) for _temp, wanted in frames]
        number += 1
        if any(name.exists() for name in names):
            continue
        published: list[tuple[Path, Path]] = []
        try:
            for (temp, _wanted), name in zip(frames, names):
                if not _publish_as(temp, name):
                    break
                published.append((temp, name))
        finally:
            if len(published) < len(names):
                for temp, name in published:
                    os.replace(name, temp)
        if len(published) == len(names):
            return names


def _move_to_trash(path: Path) -> tuple[bool, Path | None]:
    """Move a file to the Recycle Bin. Returns (moved, where it is now).

    Only QtCore is needed, so this works on a server without display
    libraries, where the window's QtGui and QtWidgets won't load.
    """
    try:
        from PyQt6.QtCore import QFile
    except ImportError:
        return False, None
    moved, where = QFile.moveToTrash(str(path))
    return bool(moved), Path(where) if where else None


def _not_recycled_reason() -> str:
    """Why a file couldn't go to the Recycle Bin, as the result shows it."""
    try:
        from PyQt6.QtCore import QFile  # noqa: F401
    except ImportError:
        return f"it couldn't be moved to the {TRASH_NAME}, which needs PyQt6 (pip install PyQt6)"
    return f"it couldn't be moved to the {TRASH_NAME}"


def _drop_trash_record(trashed: Path) -> None:
    """Windows and Linux both keep a small record of where a file came from."""
    if trashed.name.startswith("$R"):
        record = trashed.with_name("$I" + trashed.name[2:])
    else:
        record = trashed.parent.parent / "info" / f"{trashed.name}.trashinfo"
    try:
        record.unlink(missing_ok=True)
    except OSError:
        pass


def _restore_from_trash(trashed: Path | None, original: Path) -> bool:
    """Put a file from the Recycle Bin back, unless its old name is taken."""
    if trashed is None or original.exists() or not trashed.exists():
        return False
    try:
        shutil.move(str(trashed), str(original))
    except OSError as exc:
        _diag_log(f"restore from {TRASH_NAME} failed: {exc}", level="WARNING")
        return False
    _drop_trash_record(trashed)
    return True


def _second_name(src: Path) -> Path:
    """Give a file a second name beside it: "photo (original).jpg"."""
    number = 1
    while True:
        label = "original" if number == 1 else f"original {number}"
        other = src.with_name(f"{src.stem} ({label}){src.suffix}")
        number += 1
        try:
            os.link(src, other)
            return other
        except FileExistsError:
            continue
        except OSError:
            # FAT drives and some network shares have no hard links.
            if not _claim_name(other):
                continue
            try:
                shutil.copy2(src, other)
            except BaseException:
                other.unlink(missing_ok=True)
                raise
            return other


def _drop_second_name(path: Path, src: Path, mode: int) -> None:
    """Delete an extra name of ``src``. Both names share one read-only flag."""
    if path.exists():
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)  # Windows won't delete it otherwise
        path.unlink(missing_ok=True)
    os.chmod(src, mode)


def _replace_source(
    temp: Path, src: Path, wanted: Path, result: "ConvertResult", source_before=None,
) -> str:
    """Put ``temp`` where its source is, with the original in the Recycle Bin.

    The original goes there under a second name first. Its own name therefore
    always holds a complete picture, even when the power fails halfway, and
    another conversion can't take the name in between. Returns why the source
    was kept, or an empty string.
    """
    mode = stat.S_IMODE(src.stat().st_mode)
    try:
        spare = _second_name(src)
    except OSError as exc:
        _diag_log(f"no second name for {src.name}: {exc}", level="WARNING")
        return _not_recycled_reason()
    moved, trashed = _move_to_trash(spare)
    if not moved:
        _drop_second_name(spare, src, mode)
        return _not_recycled_reason()

    def forget_trashed() -> None:
        """Nothing happened to the source, so its extra copy isn't needed."""
        if trashed is not None and src.exists():
            _drop_second_name(trashed, src, mode)
            _drop_trash_record(trashed)

    edited = False

    def swap() -> None:
        # Checked on every try. Another program may save the photo while the
        # copy goes to the bin, or while we wait for that program to let go.
        nonlocal edited
        edited = source_before is not None and _file_fingerprint(src) != source_before
        if not edited:
            os.replace(temp, wanted)

    try:
        if os.name == "nt" and not mode & stat.S_IWRITE:
            os.chmod(src, stat.S_IWRITE)  # Windows won't replace a read-only file
        _retry_while_locked(swap)
    except BaseException:
        os.chmod(src, mode)
        forget_trashed()
        raise
    if edited:
        forget_trashed()
        return SOURCE_CHANGED
    if trashed is not None and os.name == "nt" and not mode & stat.S_IWRITE:
        os.chmod(trashed, mode)
    result.src_trash_path = trashed
    result.src_replaced = True
    return ""


def _keep_source(result: "ConvertResult", reason: str) -> None:
    result.src_kept_reason = reason
    result.warnings.append(f"kept original: {reason}")


def _file_fingerprint(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _copy_file_dates(src: Path, dst: Path, result: "ConvertResult") -> None:
    """Give dst the modified time of src, and on Windows its creation time too."""
    try:
        times = src.stat()
        os.utime(dst, ns=(times.st_atime_ns, times.st_mtime_ns))
        if os.name == "nt":
            # Python 3.11 has no st_birthtime. There, st_ctime is the creation time.
            _set_creation_time(dst, getattr(times, "st_birthtime_ns", times.st_ctime_ns))
    except OSError as exc:
        result.warnings.append(f"dates: couldn't copy the original's file dates ({exc})")


def _set_creation_time(path: Path, created_ns: int) -> None:
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel32.SetFileTime.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), wintypes.LPVOID, wintypes.LPVOID,
    )
    handle = kernel32.CreateFileW(
        str(path), 0x100, 0x7, None, 3, 0x02000000, None,  # write attributes, open existing
    )
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ticks = created_ns // 100 + 116444736000000000  # 100 ns steps since 1601
        filetime = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        if not kernel32.SetFileTime(handle, ctypes.byref(filetime), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


def _commit_output(
    temp: Path, wanted: Path, src: Path, result: "ConvertResult",
    *, in_place: bool, keep_reason: str = "", source_before=None, before_publish=None,
    keep_dates: bool = True,
) -> Path:
    """Publish a finished temp file and return its final path.

    An in-place output with the source's own name replaces it. If the source
    has to stay, the output gets a numbered name instead.
    """
    _flush_to_disk(temp)
    # After everything that writes to it: ExifTool would set them again.
    if keep_dates:
        _copy_file_dates(src, temp, result)
    if before_publish is not None:
        before_publish(temp)
    mode = stat.S_IMODE(src.stat().st_mode) if in_place else None
    published = None
    if in_place and _same_resolved_path(wanted, src):
        if not keep_reason and _file_fingerprint(src) != source_before:
            keep_reason = SOURCE_CHANGED
        keep_reason = keep_reason or _replace_source(temp, src, wanted, result, source_before)
        if keep_reason:
            _keep_source(result, keep_reason)
        else:
            published = wanted
    published = published or _publish_output(temp, wanted)
    if mode is not None:
        # It takes the original's place, so it gets the same permissions. On
        # Windows that's only the read-only flag.
        try:
            os.chmod(published, mode)
        except OSError as exc:
            _warn(result, f"permissions not copied from the original: {exc.strerror or exc}")
    result.written.append(published)
    return published


def _settle_source(
    opts: "ConvertOptions | None", src: Path, result: "ConvertResult",
    outputs: list[Path], *, in_place: bool, keep_reason: str = "", source_before=None,
) -> None:
    """Record the published output, then retire an in-place source."""
    def committed(source_delete: str) -> None:
        _journal_transition(
            opts, src, "committed", output=outputs[0],
            outputs=outputs if len(outputs) > 1 else None,
            result=result, source_delete=source_delete, clear_temp=True,
        )

    if not in_place:
        committed("not_requested")
        return
    if result.src_replaced:
        committed("replaced")
        return
    if result.src_kept_reason:
        committed("retained")
        return
    committed("pending")
    if not keep_reason and _file_fingerprint(src) != source_before:
        keep_reason = SOURCE_CHANGED
    if not keep_reason:
        moved, trashed = _move_to_trash(src)
        if moved and trashed is not None and source_before is not None \
                and _file_fingerprint(trashed) != source_before \
                and _restore_from_trash(trashed, src):
            keep_reason = SOURCE_CHANGED  # saved in another program in the last moment
        elif moved:
            result.src_deleted = True
            result.src_trash_path = trashed
            _journal_transition(
                opts, src, "source_deleted", output=outputs[0],
                outputs=outputs if len(outputs) > 1 else None,
                result=result, source_delete="deleted",
            )
            return
        keep_reason = keep_reason or _not_recycled_reason()
    _keep_source(result, keep_reason)
    committed("retained")


def _source_note(result: "ConvertResult") -> str:
    """Short log tag that says what happened to an in-place original."""
    if result.src_deleted or result.src_replaced:
        return f"  [original in {TRASH_NAME}]"
    return "  [original kept]" if result.src_kept_reason else ""


def _original_file(result: "ConvertResult") -> Path | None:
    """Where the untouched original is now, or None when it can't be reached."""
    path = result.src_trash_path or result.src
    if result.src_replaced and result.src_trash_path is None:
        return None
    return path if path.exists() else None


def _undo_in_place(result: "ConvertResult") -> tuple[bool, str]:
    """Take back one in-place conversion. Returns (undone, what needs attention).

    The files it wrote go to the Recycle Bin as well, so a picture that was
    edited in the meantime isn't lost.
    """
    not_restored = "the original couldn't be put back"
    if result.src_deleted or result.src_replaced:
        original = result.src_trash_path
        if original is None or not original.exists():
            return False, f"the original isn't in the {TRASH_NAME} any more"
        if result.src_replaced and result.dst is not None and result.dst.exists():
            moved, where = _move_to_trash(result.dst)
            if not moved:
                return False, f"the new picture couldn't be moved to the {TRASH_NAME}"
            if not _restore_from_trash(original, result.src):
                _restore_from_trash(where, result.dst)
                return False, not_restored
        elif result.src.exists():
            return False, "another file has its name now"
        elif not _restore_from_trash(original, result.src):
            return False, not_restored
    left = [
        path.name for path in result.written
        if path.exists() and not _same_resolved_path(path, result.src)
        and not _move_to_trash(path)[0]
    ]
    return True, f"couldn't move {', '.join(left)} to the {TRASH_NAME}" if left else ""


def _verify_output(path: Path, expected: tuple[int, int]) -> tuple[int, int]:
    """Decode every frame of a finished file. Raises when it's damaged or the wrong size."""
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError(f"Output file missing or empty: {path.name}")
    try:
        with _open_picture(path) as decoded:
            decoded.load()
            width, height = map(int, decoded.size)
            for number in range(1, getattr(decoded, "n_frames", 1)):
                decoded.seek(number)
                decoded.load()
    except Exception as exc:
        raise RuntimeError(f"Output validation failed: {exc or type(exc).__name__}") from exc
    if abs(width - expected[0]) > 1 or abs(height - expected[1]) > 1:
        raise RuntimeError(
            f"Output validation failed: output size {width}x{height}, "
            f"expected {expected[0]}x{expected[1]}"
        )
    return width, height


def _missing_frames(path: Path, frames: list[Image.Image]) -> str:
    """Say how many frames an animation lost. Repeated frames may be merged."""
    different = 1 + sum(
        one.mode != two.mode or one.size != two.size or one.tobytes() != two.tobytes()
        for one, two in zip(frames, frames[1:])
    )
    with _open_picture(path) as written:
        count = getattr(written, "n_frames", 1)
    return f"{count} of {len(frames)} frames written" if count < different else ""


def _path_is_within(path: Path, root: Path) -> bool:
    """Return whether path is root or a descendant, tolerating missing paths."""
    try:
        return Path(path).resolve(strict=False).is_relative_to(Path(root).resolve(strict=False))
    except OSError:
        return False


def _structured_output_dir(
    src: Path,
    output_dir: Path,
    preserve_structure: bool,
    base_dir: Path | None,
) -> Path:
    if preserve_structure and base_dir:
        try:
            return output_dir / src.parent.relative_to(base_dir)
        except ValueError:
            return output_dir
    return output_dir


def _parse_size_spec(spec: str) -> int | None:
    """Parse a human-readable size like '500MB' or '2GB' to bytes."""
    if not spec:
        return None
    spec = spec.strip().upper()
    multipliers = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    for suffix, mult in sorted(multipliers.items(), key=lambda x: -len(x[0])):
        if spec.endswith(suffix):
            try:
                value = int(float(spec[:-len(suffix)].strip()) * mult)
                return value if value > 0 else None
            except ValueError:
                return None
    try:
        value = int(spec)
        return value if value > 0 else None
    except ValueError:
        return None


# ── Conversion Engine ─────────────────────────────────────────────────────────

def _path_matches_exclude(rel: Path, exclude_patterns: list[str] | None = None) -> bool:
    """Return True when a relative path matches any CLI/GUI exclude glob."""
    import fnmatch
    s = rel.as_posix()
    for pat in exclude_patterns or []:
        norm = pat.replace("\\", "/")
        if fnmatch.fnmatchcase(s, norm) or fnmatch.fnmatchcase(rel.name, norm):
            return True
        if norm.endswith("/**"):
            prefix = norm[:-3].rstrip("/")
            if s == prefix or s.startswith(prefix + "/"):
                return True
        if rel.match(norm) or Path(s).match(norm):
            return True
    return False


def scan_directory(
    root: Path,
    recursive: bool = True,
    extensions: set[str] | None = None,
    on_progress=None,
    exclude_patterns: list[str] | None = None,
    max_file_size: int | None = None,
    exclude_roots: list[Path] | None = None,
    cancel_check=None,
) -> ScanResult:
    """Find all supported image files in directory.

    Resilient to symlink loops via realpath-based visited-set bookkeeping.
    Optional ``exclude_patterns`` is a list of glob-style patterns (e.g.
    ``["*.thumb.*", "**/cache/**"]``) tested against the *relative* path.
    """
    t0 = time.perf_counter()
    supported = extensions or get_supported_extensions()
    missing = {ext: hint for ext, hint in _missing_decoders().items() if ext not in supported}
    result = ScanResult()
    current_dir = None
    dir_count = 0
    visited_dirs: set[str] = set()
    exclude_patterns = exclude_patterns or []
    excluded_roots = [Path(p) for p in (exclude_roots or [])]

    def _walk(d: Path):
        if cancel_check and cancel_check():
            return
        if any(_path_is_within(d, excluded) for excluded in excluded_roots):
            return
        # Resolve to catch loops via symlink-to-ancestor; skip on permission errors.
        try:
            real = str(d.resolve(strict=False))
        except OSError:
            return
        if real in visited_dirs:
            return
        visited_dirs.add(real)
        try:
            entries = list(d.iterdir())
        except (PermissionError, OSError):
            return
        for p in entries:
            if cancel_check and cancel_check():
                return
            if _is_temp_output(p):
                continue
            try:
                if p.is_dir():
                    try:
                        rel_dir = p.relative_to(root)
                    except ValueError:
                        rel_dir = p
                    if _path_matches_exclude(rel_dir, exclude_patterns):
                        continue
                    if recursive:
                        _walk(p)
                    continue
                if not p.is_file():
                    continue
            except OSError:
                continue
            if p.suffix.lower() not in supported:
                if hint := missing.get(p.suffix.lower()):
                    result.missing[hint] = result.missing.get(hint, 0) + 1
                continue
            try:
                rel = p.relative_to(root)
            except ValueError:
                rel = p
            if _path_matches_exclude(rel, exclude_patterns):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if max_file_size is not None and st.st_size > max_file_size:
                continue
            result.files.append(p)
            result.total_size += st.st_size
            nonlocal current_dir, dir_count
            if p.parent != current_dir:
                if on_progress and current_dir is not None:
                    on_progress(len(result.files), result.total_size, str(current_dir), dir_count)
                current_dir = p.parent
                dir_count = 1
            else:
                dir_count += 1

    _walk(root)
    if on_progress and current_dir is not None:
        on_progress(len(result.files), result.total_size, str(current_dir), dir_count)
    result.files.sort()
    result.elapsed = time.perf_counter() - t0
    return result


_TEMPLATE_TOKENS = """
Supported tokens (case-sensitive, surrounded by curly braces):
  {stem}      source basename without extension
  {ext}       output extension (jpg / png / webp / avif / tiff / jxl)
  {fmt}       output format, lowercase ("jpeg", "png", ...)
  {src_dir}   leaf source directory name
  {rel_dir}   source path relative to scan root (preserves subdirs)
  {width}     output pixel width
  {height}    output pixel height
  {date}      file mtime as YYYY-MM-DD; override format via {date:%Y%m}
  {seq}       1-based sequence number; pad width via {seq:###} for zero-pad
"""


# Windows refuses these in a name, or reads them as something else: a colon
# writes into a hidden stream of the file. Names stay portable everywhere.
_FORBIDDEN_IN_NAMES = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICE_NAMES = re.compile(r"(?i)(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3])\s*(\.|$)")
_SAME_EXTENSION = {".jpg": (".jpeg", ".jpe", ".jfif"), ".tiff": (".tif",)}


def _clean_name(name: str) -> str:
    """Replace what a file or folder name can't have."""
    name = _FORBIDDEN_IN_NAMES.sub("-", name).rstrip(" .") or "_"
    return f"_{name}" if _DEVICE_NAMES.match(name) else name


MAX_NAME_LENGTH = 240  # file systems allow 255; the rest is room for "_12" and ".xmp"


def _name_length(name: str) -> int:
    """A name's length as the file system counts it: UTF-16 units on Windows, bytes elsewhere."""
    return len(name.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(name))


def _long_paths_work() -> bool:
    """Whether a whole path may pass 259 characters. On Windows that's a system setting."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        return bool(ctypes.windll.ntdll.RtlAreLongPathsEnabled())
    except (AttributeError, OSError):
        return False


def _path_from_template(
    opts: "ConvertOptions", src: Path, dest_dir: Path, size: tuple[int, int],
    fmt: str, ext: str, seq: int, page: str = "",
) -> tuple[Path, list[str]]:
    """Name an output with the template. Returns the path and what had to be changed.

    ``page`` goes into names that would otherwise be the same for every page.
    """
    notes = []
    text = _apply_output_template(
        opts.name_template, src, opts.base_dir, size[0], size[1], fmt, ext, seq)
    if re.match(r"([A-Za-z]:)?[\\/]", opts.name_template):
        notes.append("template: absolute paths rejected for safety")
        wanted = Path(Path(text).name)
    else:
        # {rel_dir} is empty for files right in the source folder.
        wanted = Path(text.replace(":", "-").lstrip("\\/"))
    *folders, name = wanted.parts or ("",)
    ending = Path(name).suffix
    if ending.lower() in (ext.lower(), *_SAME_EXTENSION.get(ext, ())):
        name = name[:-len(ending)]
    if re.search(r"\{seq(:[^}]*)?\}", opts.name_template):
        page = ""
    if not name.strip(" ."):
        # {rel_dir} alone, for a file right in the source folder.
        notes.append("template: the name came out empty, so the source's name was used")
        name = src.stem
    folders = [part if part == ".." else _clean_name(part) for part in folders]
    tail = f"{page}{ext}"
    room = MAX_NAME_LENGTH
    if not _long_paths_work():
        room = min(room, 259 - 4 - len(os.path.abspath(dest_dir.joinpath(*folders))) - 1)
    room = max(room, _name_length(tail) + 8)
    if _name_length(name + tail) > room:
        name = name[:room]
        while name and _name_length(name + tail) > room:
            name = name[:-1]
        notes.append("template: the name was too long for the file system and was shortened")
    name = _clean_name(f"{name}{tail}")
    path = dest_dir.joinpath(*folders, name)
    if not path.resolve().is_relative_to(dest_dir.resolve()):
        notes.append("template: path escapes output dir, flattened")
        path = dest_dir / name
    return path, notes


def _apply_output_template(
    template: str,
    src: Path,
    base_dir: Path | None,
    width: int,
    height: int,
    fmt: str,
    ext: str,
    seq: int,
) -> str:
    """Substitute roadmap-defined tokens in ``template``. Unknown tokens left intact."""
    import re
    from datetime import datetime

    rel_dir = ""
    if base_dir is not None:
        try:
            rel_dir = str(src.parent.relative_to(base_dir)).replace("\\", "/")
            if rel_dir == ".":
                rel_dir = ""
        except ValueError:
            rel_dir = ""

    src_dir = src.parent.name

    try:
        mtime = datetime.fromtimestamp(src.stat().st_mtime)
    except OSError:
        mtime = datetime.now()

    def repl(match: "re.Match[str]") -> str:
        key = match.group(1)
        spec = match.group(2)
        if key == "stem":
            return src.stem
        if key == "ext":
            return ext.lstrip(".")
        if key == "fmt":
            return fmt.lower()
        if key == "src_dir":
            return src_dir
        if key == "rel_dir":
            return rel_dir
        if key == "width":
            return str(width)
        if key == "height":
            return str(height)
        if key == "date":
            return mtime.strftime(spec) if spec else mtime.strftime("%Y-%m-%d")
        if key == "seq":
            if spec and set(spec) == {"#"}:
                return str(seq).zfill(len(spec))
            return str(seq)
        return match.group(0)  # leave unknown token untouched

    return re.sub(r"\{([a-z_]+)(?::([^}]*))?\}", repl, template)


_WATERMARK_POSITIONS = {
    "top-left":      lambda iw, ih, ww, wh, m: (m, m),
    "top":           lambda iw, ih, ww, wh, m: ((iw - ww) // 2, m),
    "top-right":     lambda iw, ih, ww, wh, m: (iw - ww - m, m),
    "left":          lambda iw, ih, ww, wh, m: (m, (ih - wh) // 2),
    "center":        lambda iw, ih, ww, wh, m: ((iw - ww) // 2, (ih - wh) // 2),
    "right":         lambda iw, ih, ww, wh, m: (iw - ww - m, (ih - wh) // 2),
    "bottom-left":   lambda iw, ih, ww, wh, m: (m, ih - wh - m),
    "bottom":        lambda iw, ih, ww, wh, m: ((iw - ww) // 2, ih - wh - m),
    "bottom-right":  lambda iw, ih, ww, wh, m: (iw - ww - m, ih - wh - m),
}


def _apply_watermark(
    img: "Image.Image", spec: str,
    policy: DecodeResourcePolicy | None = None,
) -> "Image.Image":
    """spec format: 'TEXT|position|opacity' or 'image.png|position|opacity'.

    position one of: top-left top top-right left center right
                     bottom-left bottom bottom-right (default: bottom-right)
    opacity: float 0.0-1.0 (default 0.6)
    margin: hard-coded 16 px for now; configurable in a later pass.
    """
    parts = spec.split("|")
    payload = parts[0]
    position = parts[1] if len(parts) > 1 and parts[1] else "bottom-right"
    try:
        opacity = float(parts[2]) if len(parts) > 2 and parts[2] else 0.6
    except ValueError:
        opacity = 0.6
    opacity = max(0.0, min(1.0, opacity))
    margin = 16
    pos_fn = _WATERMARK_POSITIONS.get(position, _WATERMARK_POSITIONS["bottom-right"])

    base = img.convert("RGBA") if img.mode != "RGBA" else img.copy()
    iw, ih = base.size

    # Treat payload as a filesystem path when it exists; otherwise text.
    payload_path = Path(payload) if payload else None
    if payload_path and payload_path.is_file():
        with _open_picture(payload_path) as _wm_src:
            _enforce_decode_resource_policy(
                _wm_src, policy or DecodeResourcePolicy(), load=True,
            )
            mark = _wm_src.convert("RGBA")
    else:
        from PIL import ImageDraw, ImageFont
        font_size = max(20, min(iw, ih) // 24)
        try:
            font = ImageFont.truetype("DejaVuSans-Bold.ttf", font_size)
        except OSError:
            font = ImageFont.load_default()
        # Measure text once on a throwaway draw.
        probe_layer = _Image_module_alias().new("RGBA", (1, 1), (0, 0, 0, 0))
        d = ImageDraw.Draw(probe_layer)
        try:
            bbox = d.textbbox((0, 0), payload, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        except Exception:
            tw, th = d.textlength(payload, font=font), font_size
        mark = _Image_module_alias().new("RGBA", (int(tw) + 8, int(th) + 8), (0, 0, 0, 0))
        d2 = ImageDraw.Draw(mark)
        d2.text((4, 4), payload, font=font, fill=(255, 255, 255, 255))

    if opacity < 1.0:
        alpha = mark.split()[-1].point(lambda a: int(a * opacity))
        mark.putalpha(alpha)

    ww, wh = mark.size
    pos = pos_fn(iw, ih, ww, wh, margin)
    base.alpha_composite(mark, dest=pos)
    return base if has_transparency(img) else base.convert("RGB")


def _Image_module_alias():
    # Local import alias to avoid shadowing the top-level Image name in this helper.
    from PIL import Image as _I
    return _I


def _apply_canvas(img: "Image.Image", canvas_size: tuple[int, int],
                   bg_color: tuple[int, int, int, int] | str = (0, 0, 0, 0)) -> "Image.Image":
    """Center the image on a new canvas of ``canvas_size`` filled with ``bg_color``."""
    cw, ch = canvas_size
    if isinstance(bg_color, str):
        bg_color = _parse_color(bg_color)
    clear = img.mode in ("RGBA", "LA", "PA") or (len(bg_color) == 4 and bg_color[3] < 255)
    base = Image.new("RGBA" if clear else "RGB", (cw, ch), bg_color)
    iw, ih = img.size
    # Scale-to-fit
    scale = min(cw / iw, ch / ih)
    new_w = max(1, int(iw * scale))
    new_h = max(1, int(ih * scale))
    if (new_w, new_h) != (iw, ih):
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    offset = ((cw - new_w) // 2, (ch - new_h) // 2)
    if clear:
        base.alpha_composite(img.convert("RGBA"), offset)
    else:
        base.paste(img, offset)
    return base


# ── Editing layer ─────────────────────────────────────────────────────────────
# Folded in from ImageForge (Canvas/JS editor) as batch-appropriate per-image
# operations. Interactive-only ImageForge features (freehand annotation, the
# before/after slider) don't map onto a headless batch pipeline and are omitted.

SOCIAL_PRESETS = {
    "instagram-post": (1080, 1080),
    "instagram-story": (1080, 1920),
    "facebook-cover": (1200, 630),
    "facebook-header": (820, 312),
    "x-header": (1500, 500),
    "youtube-thumbnail": (1280, 720),
    "linkedin-banner": (1584, 396),
    "og-image": (1200, 628),
}

# Adjustment presets mirror ImageForge's filter presets. Numeric values stack
# additively with explicit flags; booleans OR together.
ADJUST_PRESETS = {
    "vivid": {"saturation": 30, "contrast": 15},
    "muted": {"saturation": -30, "contrast": -10},
    "bw": {"grayscale": True, "contrast": 10},
    "vintage": {"sepia": True, "saturation": -15, "contrast": -5},
    "cold": {"saturation": -10, "tint": "#3a6ea5@18"},
    "warm": {"saturation": 8, "tint": "#e0a04a@16"},
}


def _parse_hex_rgb(spec, default=(255, 255, 255)) -> tuple[int, int, int]:
    """Parse '#RRGGBB' / 'RRGGBB' / named color to an (r, g, b) tuple."""
    if not spec:
        return default
    s = str(spec).strip()
    hex_str = s[1:] if s.startswith("#") else s
    if len(hex_str) == 6:
        try:
            return tuple(int(hex_str[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
        except ValueError:
            pass
    try:
        from PIL import ImageColor
        return ImageColor.getrgb(s)[:3]
    except Exception:
        return default


def _has_edits(opts: "ConvertOptions") -> bool:
    """True when any editing-layer field is active (skips the pass otherwise)."""
    return bool(
        getattr(opts, "brightness", 0) or getattr(opts, "contrast", 0)
        or getattr(opts, "saturation", 0) or getattr(opts, "sharpness", 0)
        or getattr(opts, "blur", 0) or getattr(opts, "hue", 0)
        or getattr(opts, "grayscale", False) or getattr(opts, "sepia", False)
        or getattr(opts, "invert", False) or getattr(opts, "vignette", 0)
        or getattr(opts, "grain", 0) or getattr(opts, "tint", None)
        or getattr(opts, "border_width", 0)
    )


def _split_alpha(img: "Image.Image"):
    """Return (rgb_image, alpha_channel_or_None), preserving transparency."""
    img = _plain_channels(_reduce_depth(img))
    if img.mode in ("RGBA", "LA"):
        rgba = img.convert("RGBA")
        return rgba.convert("RGB"), rgba.getchannel("A")
    return img.convert("RGB"), None


def _merge_alpha(rgb: "Image.Image", alpha):
    if alpha is None:
        return rgb
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out


def _apply_hue_rotation(rgb: "Image.Image", degrees: int) -> "Image.Image":
    """Rotate hue by ``degrees`` (0-360) via the HSV colour space."""
    shift = int(round((degrees % 360) / 360.0 * 256)) & 0xFF
    if shift == 0:
        return rgb
    from PIL import Image as _I
    h, s, v = rgb.convert("HSV").split()
    h = h.point(lambda x: (x + shift) & 0xFF)
    return _I.merge("HSV", (h, s, v)).convert("RGB")


def _apply_sepia(rgb: "Image.Image") -> "Image.Image":
    from PIL import ImageOps
    gray = ImageOps.grayscale(rgb)
    return ImageOps.colorize(gray, black=(30, 18, 8), white=(255, 240, 200)).convert("RGB")


def _apply_vignette(rgb: "Image.Image", strength: int) -> "Image.Image":
    strength = max(0, min(100, int(strength)))
    if strength <= 0:
        return rgb
    from PIL import Image as _I, ImageDraw, ImageFilter, ImageEnhance
    w, h = rgb.size
    mask = _I.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((-w * 0.15, -h * 0.15, w * 1.15, h * 1.15), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(w, h) / 8.0))
    factor = 1.0 - strength / 100.0 * 0.85
    dark = ImageEnhance.Brightness(rgb).enhance(factor)
    # mask=255 at centre keeps rgb; edges fall to the darkened copy.
    return _I.composite(rgb, dark, mask)


def _apply_grain(rgb: "Image.Image", strength: int) -> "Image.Image":
    strength = max(0, min(100, int(strength)))
    if strength <= 0:
        return rgb
    from PIL import Image as _I, ImageChops
    w, h = rgb.size
    sigma = strength / 100.0 * 48.0
    noise = _I.effect_noise((w, h), sigma)  # L mode, mean ~128
    noise_rgb = _I.merge("RGB", (noise, noise, noise))
    grained = ImageChops.add(rgb, noise_rgb, scale=1.0, offset=-128)
    return _I.blend(rgb, grained, min(1.0, strength / 100.0))


def _apply_tint(rgb: "Image.Image", spec: str) -> "Image.Image":
    """spec: 'COLOR@STRENGTH' (strength 0-100). Multiply-blend colour cast."""
    color_part, strength = spec, 30
    if "@" in spec:
        color_part, _, s = spec.partition("@")
        try:
            strength = int(float(s))
        except ValueError:
            strength = 30
    strength = max(0, min(100, strength))
    from PIL import Image as _I, ImageChops
    overlay = _I.new("RGB", rgb.size, _parse_hex_rgb(color_part, (255, 255, 255)))
    tinted = ImageChops.multiply(rgb, overlay)
    return _I.blend(rgb, tinted, strength / 100.0)


def _apply_edits(img: "Image.Image", opts: "ConvertOptions",
                 result: "ConvertResult | None" = None) -> "Image.Image":
    """Apply the folded-in ImageForge editing layer to a single image.

    Order: colour/tone adjustments -> tonal toggles -> effects -> border.
    Alpha is split off up front and re-applied so transparency survives.
    """
    if not _has_edits(opts):
        return img
    from PIL import ImageEnhance, ImageOps, ImageFilter
    rgb, alpha = _split_alpha(img)

    if getattr(opts, "brightness", 0):
        rgb = ImageEnhance.Brightness(rgb).enhance(max(0.0, 1 + opts.brightness / 100.0))
    if getattr(opts, "contrast", 0):
        rgb = ImageEnhance.Contrast(rgb).enhance(max(0.0, 1 + opts.contrast / 100.0))
    if getattr(opts, "saturation", 0):
        rgb = ImageEnhance.Color(rgb).enhance(max(0.0, 1 + opts.saturation / 100.0))
    if getattr(opts, "hue", 0):
        rgb = _apply_hue_rotation(rgb, opts.hue)
    if getattr(opts, "sharpness", 0):
        rgb = ImageEnhance.Sharpness(rgb).enhance(1 + max(0, min(100, opts.sharpness)) / 100.0 * 2.0)
    if getattr(opts, "blur", 0):
        rgb = rgb.filter(ImageFilter.GaussianBlur(radius=max(0.0, min(20.0, float(opts.blur)))))
    if getattr(opts, "grayscale", False):
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    if getattr(opts, "sepia", False):
        rgb = _apply_sepia(rgb)
    if getattr(opts, "invert", False):
        rgb = ImageOps.invert(rgb)
    if getattr(opts, "vignette", 0):
        rgb = _apply_vignette(rgb, opts.vignette)
    if getattr(opts, "grain", 0):
        rgb = _apply_grain(rgb, opts.grain)
    if getattr(opts, "tint", None):
        rgb = _apply_tint(rgb, opts.tint)

    out = _merge_alpha(rgb, alpha)

    bw = getattr(opts, "border_width", 0) or 0
    if bw > 0:
        color = _parse_hex_rgb(getattr(opts, "border_color", "#ffffff"), (255, 255, 255))
        if out.mode == "RGBA":
            color = color + (255,)
        out = ImageOps.expand(out, border=int(bw), fill=color)

    if result is not None:
        result.warnings.append("edit: applied image adjustments")
    return out


# How profiles with an HDR curve are called, when they don't have the numbers.
HDR_PROFILE_NAME = re.compile(
    r"(?:^|[^a-z0-9]|2100|2020)(?:(?P<pq>pq|peq)|hlg)(?![a-z0-9])|(?P<st>st[ _-]?2084)|std-b67")


def _color_code(meta: dict) -> tuple[int, int]:
    """The H.273 numbers for a picture's primaries and brightness curve (2 is unknown)."""
    if code := meta.get("color_code"):
        return code
    profile = meta.get("icc_profile")
    if not profile or profile[12:16] == b"prtr":
        return 2, 2
    try:
        for entry in range(132, 132 + 12 * struct.unpack_from(">I", profile, 128)[0], 12):
            name, start = struct.unpack_from(">4sI", profile, entry)
            if name == b"cicp":
                return profile[start + 8], profile[start + 9]
        name = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(profile))).lower()
    except Exception:
        return 2, 2
    if not (found := HDR_PROFILE_NAME.search(name)):
        return 2, 2
    primaries = 12 if re.search("dci|p3", name) else 1 if re.search("srg|709", name) else 9
    return primaries, 16 if found["pq"] or found["st"] else 18


def _detect_hdr(meta: dict) -> str | None:
    """'pq' or 'hlg' when a picture is stored with one of the HDR curves.

    Wide colors like Display P3 and extra bits aren't HDR by themselves.
    """
    return HDR_CURVES.get(_color_code(meta)[1])


# Linear light to linear sRGB, by H.273 color number.
TO_SRGB_PRIMARIES = {
    9: ((1.660491, -0.587641, -0.072850), (-0.124550, 1.132900, -0.008349),
        (-0.018151, -0.100579, 1.118730)),
    12: ((1.224940, -0.224940, 0.0), (-0.042057, 1.042057, 0.0),
         (-0.019638, -0.078636, 1.098274)),
    1: ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
}


def _tone_map_hdr(
    img: "Image.Image", curve: str, transfer: str = "pq", primaries: int = 9,
    src: Path | None = None,
) -> "Image.Image":
    """Bring a PQ or HLG picture down to normal brightness and sRGB colors.

    curve : 'reinhard', 'hable' (Uncharted 2) or 'clip', which cuts everything
    brighter than white paper. HEIC files are read again with all their bits.
    """
    if curve == "none":
        return img
    try:
        import numpy as np
    except ImportError:
        raise RuntimeError(
            "numpy is required for --tone-map. Install it: pip install numpy"
        )
    alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") else None
    if img.mode in DEEP_GRAY_MODES:
        pixels = np.repeat(np.asarray(_reduce_depth(img, 16))[..., None], 3, axis=-1)
    else:
        pixels = np.asarray(img.convert("RGB"))
    if src is not None and src.suffix.lower() in HEIC_EXTS:
        try:
            deep = pillow_heif.open_heif(str(src), convert_hdr_to_8bit=False)
            if deep.mode in ("RGB;16", "RGBA;16") and deep.size == img.size:
                pixels = np.asarray(deep)[..., :3]
        except Exception:
            pass  # 8 bits work too, with a little more banding

    signal = np.linspace(0, 1, 65536 if pixels.dtype == np.uint16 else 256)
    if transfer == "pq":
        # SMPTE ST 2084, as a multiple of the 203 nits of white paper (BT.2408).
        root = signal ** (32 / 2523)
        light = 10000 / 203 * (
            np.maximum(root - 0.8359375, 0) / (18.8515625 - 18.6875 * root)
        ) ** (16384 / 2610)
    else:
        light = np.where(
            signal <= 0.5, signal ** 2 / 3,
            (np.exp((signal - 0.55991073) / 0.17883277) + 0.28466892) / 12)
    light = light.astype(np.float32)
    matrix = np.array(TO_SRGB_PRIMARIES.get(primaries, TO_SRGB_PRIMARIES[9]), np.float32)
    levels = np.linspace(0, 1, 65536)
    encoded = np.round(255 * np.where(
        levels <= 0.0031308, levels * 12.92, 1.055 * levels ** (1 / 2.4) - 0.055)).astype(np.uint8)

    def filmic(x):
        return (x * (0.15 * x + 0.05) + 0.004) / (x * (0.15 * x + 0.5) + 0.06) - 0.02 / 0.3

    finished = np.empty(pixels.shape, np.uint8)
    rows = max(1, 1_000_000 // pixels.shape[1])
    for top in range(0, len(pixels), rows):
        part = light[pixels[top:top + rows]]
        if transfer == "hlg":
            # How a 1000-nit screen shows it.
            luma = part @ np.array((0.2627, 0.6780, 0.0593), np.float32)
            part *= 1000 / 203 * luma[..., None] ** 0.2
        part = np.maximum(part @ matrix.T, 0)
        if curve == "reinhard":
            part = part / (1 + part)
        elif curve == "hable":
            part = filmic(2 * part) / filmic(11.2)
        finished[top:top + rows] = encoded[(np.clip(part, 0, 1) * 65535 + 0.5).astype(np.uint16)]
    mapped = Image.fromarray(finished)
    if alpha is not None:
        mapped.putalpha(alpha)
    return mapped


def _psnr(a: "Image.Image", b: "Image.Image") -> float:
    """Compute PSNR between two images. Returns +inf when identical."""
    try:
        import numpy as np
    except ImportError:
        raise RuntimeError(
            "numpy is required for --target-psnr. Install it: pip install numpy"
        )
    if a.size != b.size:
        return 0.0
    ma = np.asarray(a.convert("RGB"), dtype=np.float32)
    mb = np.asarray(b.convert("RGB"), dtype=np.float32)
    mse = float(np.mean((ma - mb) ** 2))
    if mse == 0:
        return float("inf")
    return 20.0 * float(np.log10(255.0)) - 10.0 * float(np.log10(mse))


def _ssimulacra2_score(a: "Image.Image", b: "Image.Image") -> float:
    """Compute SSIMULACRA2 between two PIL images. Higher is better (100 = identical)."""
    try:
        import numpy as np
        from ssimulacra2.ssimulacra2 import (
            srgb_to_linear, linear_rgb_to_xyb, make_positive_xyb,
            blur_image, ssim_map, edge_diff_map, downsample,
            Msssim, MsssimScale, kNumScales,
        )
    except ImportError:
        raise RuntimeError(
            "ssimulacra2 is required for --target-ssimulacra2. "
            "Install it: pip install ssimulacra2"
        )
    if a.size != b.size:
        return 0.0
    if min(a.size) < 8:
        return 0.0
    orig = np.asarray(a.convert("RGB"), dtype=np.float64)
    dist = np.asarray(b.convert("RGB"), dtype=np.float64)
    orig_linear = srgb_to_linear(orig)
    dist_linear = srgb_to_linear(dist)
    img1 = make_positive_xyb(linear_rgb_to_xyb(orig_linear))
    img2 = make_positive_xyb(linear_rgb_to_xyb(dist_linear))
    msssim = Msssim()
    for scale in range(kNumScales):
        if img1.shape[0] < 8 or img1.shape[1] < 8:
            break
        sigma1_sq = blur_image(img1 * img1)
        sigma2_sq = blur_image(img2 * img2)
        sigma12 = blur_image(img1 * img2)
        mu1 = blur_image(img1)
        mu2 = blur_image(img2)
        sd = MsssimScale()
        sd.avg_ssim = ssim_map(mu1, mu2, sigma1_sq, sigma2_sq, sigma12)
        sd.avg_edgediff = edge_diff_map(img1, mu1, img2, mu2)
        msssim.scales.append(sd)
        if scale < kNumScales - 1:
            orig_linear = downsample(orig_linear, 2, 2)
            dist_linear = downsample(dist_linear, 2, 2)
            img1 = make_positive_xyb(linear_rgb_to_xyb(orig_linear))
            img2 = make_positive_xyb(linear_rgb_to_xyb(dist_linear))
    return float(msssim.score())


QUALITY_SCORE_BAND = 5.0  # a score this far above the target is close enough
JPEG_420_BELOW = 60.0     # under this SSIMULACRA2 score, 4:2:0 gives more for the bytes


def _binary_search_quality(
    img: "Image.Image",
    out_fmt: str,
    target: float,
    mode: str,
    base_kwargs: dict,
    qmin: int = 50,
    qmax: int = 95,
    max_iters: int = 8,
    stats: dict | None = None,
) -> tuple[int, int, float]:
    """Binary-search the quality knob to hit a target.

    mode == 'target-kb' -> target = output size in kilobytes
    mode == 'target-psnr' -> target = minimum PSNR (dB) vs source
    mode == 'target-ssimulacra2' -> target = minimum SSIMULACRA2 score

    A SSIMULACRA2 score inside [target, target + QUALITY_SCORE_BAND] ends the
    search: the tries after it cost an encode and a metric run each and move
    the result by a point or two. ``stats["tries"]`` counts the encodes.

    Returns (best_quality, best_size, best_metric).
    """
    import io as _io
    best_q = qmax
    best_size = -1
    best_metric = 0.0
    met = False  # a try that reaches the target replaces every try that missed it
    lo, hi = qmin, qmax
    # The same settings as the final save, so a size target measures the
    # file that's really written.
    search_kwargs = {k: v for k, v in base_kwargs.items() if k != "quality"}
    for _ in range(max_iters):
        q = (lo + hi) // 2
        if q < qmin or q > qmax:
            break
        buf = _io.BytesIO()
        kwargs = dict(search_kwargs); kwargs["quality"] = q
        try:
            _write_image(img, buf, out_fmt, kwargs)
        except Exception:
            break
        if stats is not None:
            stats["tries"] = stats.get("tries", 0) + 1
        cur_size = int(buf.tell())
        size_kb = cur_size / 1024.0
        if mode == "target-kb":
            if size_kb <= target:
                if not met or q > best_q:
                    best_q, best_size, best_metric = q, cur_size, size_kb
                met = True
                lo = q + 1
            else:
                if not met and (best_size < 0 or cur_size < best_size):
                    best_q, best_size, best_metric = q, cur_size, size_kb
                hi = q - 1
        elif mode == "target-psnr":
            buf.seek(0)
            with _open_picture(buf, (out_fmt,)) as decoded:
                metric = _psnr(img, decoded)
            if metric >= target:
                if not met or q < best_q:
                    best_q, best_size, best_metric = q, cur_size, metric
                met = True
                hi = q - 1
            else:
                if not met and (best_size < 0 or metric > best_metric):
                    best_q, best_size, best_metric = q, cur_size, metric
                lo = q + 1
        else:  # target-ssimulacra2
            buf.seek(0)
            with _open_picture(buf, (out_fmt,)) as decoded:
                metric = _ssimulacra2_score(img, decoded)
            if metric >= target:
                if not met or q < best_q:
                    best_q, best_size, best_metric = q, cur_size, metric
                met = True
                if metric <= target + QUALITY_SCORE_BAND:
                    break
                hi = q - 1
            else:
                if not met and (best_size < 0 or metric > best_metric):
                    best_q, best_size, best_metric = q, cur_size, metric
                lo = q + 1
        if lo > hi:
            break
    return best_q, best_size, best_metric


def _jpeg_score(img: "Image.Image", save_kwargs: dict, quality: int) -> float:
    """SSIMULACRA2 score of ``img`` saved as JPEG with these arguments."""
    import io as _io
    kwargs = {k: v for k, v in save_kwargs.items() if k != "optimize"}
    kwargs["quality"] = quality
    buf = _io.BytesIO()
    img.save(buf, "JPEG", **kwargs)
    buf.seek(0)
    with _open_picture(buf, ("JPEG",)) as decoded:
        return _ssimulacra2_score(img, decoded)


def _search_at_420(
    img: "Image.Image",
    target: float,
    mode: str,
    save_kwargs: dict,
    found: tuple[int, int, float],
    stats: dict | None = None,
) -> tuple[int, int, float] | None:
    """Repeat a JPEG quality search at 4:2:0 when the 4:4:4 result scores low.

    Under a SSIMULACRA2 score of about 60, full-resolution color costs bytes
    that buy more as a higher quality setting. ``found`` is the 4:4:4 result.
    Returns the 4:2:0 result when it is the better one: the smaller file when
    both reach a score target, the better-looking one when both fit a size.
    """
    quality, size, metric = found
    if size < 0 or mode not in ("target-kb", "target-ssimulacra2"):
        return None
    try:
        score = metric if mode == "target-ssimulacra2" else _jpeg_score(img, save_kwargs, quality)
        if score >= JPEG_420_BELOW:
            return None
        kwargs = dict(save_kwargs, subsampling=2)
        again = _binary_search_quality(img, "JPEG", target, mode, kwargs, stats=stats)
        if again[1] < 0:
            return None
        if stats is not None:
            stats["tried_420"] = True
        if mode == "target-ssimulacra2":
            met, met_again = metric >= target, again[2] >= target
            if met != met_again:
                better = met_again
            elif met:
                better = again[1] < size
            else:
                better = again[2] > metric
        else:
            fits, fits_again = size <= target * 1024, again[1] <= target * 1024
            if fits != fits_again:
                better = fits_again
            elif not fits:
                better = again[1] < size
            else:
                better = _jpeg_score(img, kwargs, again[0]) > score
    except (RuntimeError, OSError, ValueError):
        return None  # no metric library, or an encode that failed: keep 4:4:4
    return again if better else None


def _is_photographic(img: Image.Image) -> bool:
    """Heuristic: photographic content has many unique colors in a small sample."""
    try:
        thumb = img.copy()
        thumb.thumbnail((64, 64), Image.Resampling.NEAREST)
        thumb = _reduce_depth(thumb)
        if thumb.mode not in ("RGB", "RGBA", "L"):
            thumb = thumb.convert("RGB")
        colors = thumb.getcolors(maxcolors=4096 + 1)
        if colors is None:
            return True
        return len(colors) > 256
    except Exception:
        return True


def has_transparency(img: Image.Image) -> bool:
    """Check if image has actual transparency data."""
    if img.mode in ("RGBA", "LA", "PA"):
        alpha = img.getchannel("A")
        extrema = alpha.getextrema()
        return extrema[0] < 255  # has non-opaque pixels
    if "transparency" in img.info:
        if img.mode.startswith("I;16"):
            img = _reduce_depth(img)
        try:
            alpha = img.convert("RGBA").getchannel("A")
            return alpha.getextrema()[0] < 255
        except Exception:
            # A malformed tRNS chunk is safer treated as transparent than
            # flattened into a lossy JPEG by auto format selection.
            return True
    return False


def _mpo_entry_is_extra(img: Image.Image, entry: dict) -> bool:
    """True for the previews and HDR gain maps cameras store behind a photo."""
    kind = str((entry.get("Attribute") or {}).get("MPType", ""))
    if kind.startswith("Large Thumbnail"):
        return True
    offset, size = entry.get("DataOffset"), entry.get("Size")
    if not kind.startswith("Undefined") or not offset or not size:
        return False
    try:
        with open(img.filename, "rb") as fp:
            # Offsets count from the index, which sits near the start of the file.
            index = fp.read(1024 * 1024).find(b"MPF\0")
            if index < 0:
                return False
            fp.seek(index + 4 + int(offset))
            head = fp.read(min(int(size), 64 * 1024)).lower()
    except (OSError, TypeError, ValueError, AttributeError):
        return False
    return head.startswith(b"\xff\xd8") and (b"hdrgainmap" in head or b"hdr-gain-map" in head)


def _picture_count(img: Image.Image) -> int:
    """Return how many separate pictures an opened file holds.

    Call it right after opening: rotating or copying the image loses the count.
    """
    total = max(1, int(getattr(img, "n_frames", 1) or 1))
    entries = (getattr(img, "mpinfo", None) or {}).get(0xB002)
    if total > 1 and entries:
        total -= sum(1 for entry in entries[1:] if _mpo_entry_is_extra(img, entry))
    return max(1, total)


def _has_motion_video(img: Image.Image, src: Path) -> bool:
    """True for a photo with a short video behind the picture in the same file."""
    xmp = img.info.get("xmp") or b""
    if isinstance(xmp, str):
        xmp = xmp.encode("utf-8", "replace")
    try:
        with open(src, "rb") as fp:
            if not MOTION_PHOTO_XMP.search(xmp):
                # Older Samsung phones only leave their own mark at the very end.
                fp.seek(-4, os.SEEK_END)
                if fp.read(4) != b"SEFT":
                    return False
            # The mark can outlive the video, so look for the video itself.
            fp.seek(0)
            return MOTION_PHOTO_VIDEO.search(fp.read()) is not None
    except OSError:
        return False


MOTION_PHOTO_XMP = re.compile(rb"""(MotionPhoto|MicroVideo)\s*(=\s*["']1["']|>\s*1\s*<)""")
MOTION_PHOTO_VIDEO = re.compile(rb"ftyp(isom|iso\d|mp4\d|avc1|qt  |MSNV|3gp\d)")


def _has_hdr_layer(img: Image.Image, src: Path) -> bool:
    """True for a photo with a gain map, which HDR screens use to brighten highlights."""
    if any("hdrgainmap" in str(kind).lower() for kind in img.info.get("aux") or ()):
        return True
    if img.format not in ("JPEG", "MPO"):
        return False
    try:
        return HDR_LAYER_MARK.search(src.read_bytes()) is not None
    except OSError:
        return False


_ORIENTATION_TURNS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE, 8: Image.Transpose.ROTATE_90,
}


def _without_gain_map_xmp(xmp):
    """Drop the XMP that points at a gain map: its sizes and offsets are the original's."""
    text = isinstance(xmp, str)
    data = xmp.encode("utf-8") if text else bytes(xmp)
    data = re.sub(rb'\s(?:hdrgm|Container|Item):[A-Za-z]+="[^"]*"', b"", data)
    data = re.sub(rb"<Container:Directory>.*?</Container:Directory>", b"", data, flags=re.S)
    data = re.sub(rb"<hdrgm:([A-Za-z]+)>.*?</hdrgm:\1>", b"", data, flags=re.S)
    return data.decode("utf-8") if text else data


def _save_jpeg_with_gain_map(
    img: Image.Image, path: Path, arguments: dict, src: Path, orientation: int,
) -> str:
    """Write the finished picture as JPEG with the original's gain map.

    The gain map gets the same turn as the picture and a size that divides
    it evenly. Returns "" when it worked, otherwise why it didn't.
    """
    try:
        if src.suffix.lower() in HEIC_EXTS:
            gain, fields = _apple_gain_map(src)
        else:
            source = pyvips.Image.new_from_file(str(src))
            if not source.get_typeof("gainmap-data"):
                return "libvips found no gain map in the original"
            with Image.open(io.BytesIO(source.get("gainmap-data"))) as stored:
                gain = stored.convert("L" if stored.mode in ("1", "L") else "RGB")
            fields = {field: (source.get_typeof(field), source.get(field))
                      for field in source.get_fields()
                      if field.startswith("gainmap-") and field != "gainmap-data"}
        if orientation in _ORIENTATION_TURNS:
            gain = gain.transpose(_ORIENTATION_TURNS[orientation])
        base = img if img.mode == "RGB" else img.convert("RGB")
        scale = max(1, round(base.width / gain.width))
        size = (max(1, base.width // scale), max(1, base.height // scale))
        if gain.size != size:
            gain = gain.resize(size, Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        gain.save(encoded, "JPEG", quality=95)
        image = pyvips.Image.new_from_memory(
            base.tobytes(), base.width, base.height, 3, "uchar",
        ).copy(interpretation="srgb")
        for field, (kind, value) in fields.items():
            image.set_type(kind, field, value)
        image.set_type(pyvips.GValue.blob_type, "gainmap-data", encoded.getvalue())
        image.set_type(fields.get("gainmap-scale-factor", (pyvips.GValue.gint_type,))[0],
                       "gainmap-scale-factor", scale)
        for key, field in (("exif", "exif-data"), ("icc_profile", "icc-profile-data"), ("xmp", "xmp-data")):
            if value := arguments.get(key):
                image.set_type(pyvips.GValue.blob_type, field,
                               value.encode("utf-8") if isinstance(value, str) else bytes(value))
        image.jpegsave(
            str(path), Q=int(arguments.get("quality", 85)),
            optimize_coding=bool(arguments.get("optimize")),
            interlace=bool(arguments.get("progressive")),
            subsample_mode="off" if arguments.get("subsampling") == 0 else "on",
        )
        _add_gain_map_xmp(path, {field: value for field, (_kind, value) in fields.items()})
        return ""
    except (pyvips.Error, OSError, ValueError, NotImplementedError) as exc:
        return str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__


_APPLE_GAIN_MAP = "urn:com:apple:photo:2020:aux:hdrgainmap"


def _apple_maker_values(note: bytes, tags) -> dict:
    """Rational values of the given tags in an Apple iOS maker note."""
    if not note or not bytes(note).startswith(b"Apple iOS\0"):
        return {}
    note = bytes(note)
    order = ">" if note[12:14] == b"MM" else "<"
    found = {}
    for i in range(struct.unpack(order + "H", note[14:16])[0]):
        at = 16 + 12 * i
        if at + 12 > len(note):
            break
        tag, kind, _count, offset = struct.unpack(order + "HHII", note[at:at + 12])
        if tag in tags and kind in (5, 10) and offset + 8 <= len(note):
            num, den = struct.unpack(order + ("ii" if kind == 10 else "II"), note[offset:offset + 8])
            if den:
                found[tag] = num / den
    return found


def _apple_gain_map(src: Path):
    """An iPhone HDR photo's gain map, re-encoded the Ultra HDR way, and its libvips fields.

    Apple brightens a linear pixel by 1 + (headroom - 1) * g, with g the stored
    value through the sRGB curve and the headroom worked out from maker note
    tags 33 and 48 (Apple's "Applying Apple HDR effect to your photos"; checked
    against johncf/apple-hdr-heic, MIT). Ultra HDR stores log2(boost) /
    log2(headroom) for a gain from 1 up to the headroom.
    """
    heif = pillow_heif.open_heif(str(src))
    ids = (heif.info.get("aux") or {}).get(_APPLE_GAIN_MAP)
    if not ids:
        raise ValueError("the photo has no Apple gain map")
    stored = heif.get_aux_image(ids[0]).to_pillow().convert("L")
    with Image.open(src) as picture:
        note = picture.getexif().get_ifd(0x8769).get(0x927C)
    values = _apple_maker_values(note, (33, 48))
    if len(values) < 2:
        raise ValueError("the maker note has no HDR headroom")
    maker33, maker48 = values[33], values[48]
    if maker33 < 1.0:
        stops = -20.0 * maker48 + 1.8 if maker48 <= 0.01 else -0.101 * maker48 + 1.601
    else:
        stops = -70.0 * maker48 + 3.0 if maker48 <= 0.01 else -0.303 * maker48 + 2.303
    headroom = 2.0 ** stops
    if headroom < 1.01:
        raise ValueError("the photo has no HDR headroom")
    table = []
    for level in range(256):
        c = level / 255
        linear = c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        table.append(round(255 * math.log2(1 + (headroom - 1) * linear) / math.log2(headroom)))
    per_channel = pyvips.GValue.array_double_type
    fields = {
        "gainmap-max-content-boost": (per_channel, [headroom] * 3),
        "gainmap-min-content-boost": (per_channel, [1.0] * 3),
        "gainmap-gamma": (per_channel, [1.0] * 3),
        "gainmap-offset-sdr": (per_channel, [0.0] * 3),
        "gainmap-offset-hdr": (per_channel, [0.0] * 3),
        "gainmap-hdr-capacity-min": (pyvips.GValue.gdouble_type, 1.0),
        "gainmap-hdr-capacity-max": (pyvips.GValue.gdouble_type, headroom),
        "gainmap-use-base-cg": (pyvips.GValue.gint_type, 1),
    }
    return stored.point(table), fields


_XMP_APP1_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
_HDRGM_NS = 'xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"'


def _jpeg_header_segments(data: bytes, start: int = 0):
    """(start, marker, end) of each segment between SOI and the scan."""
    pos = start + 2
    while pos + 4 <= len(data) and data[pos] == 0xFF and data[pos + 1] not in (0xDA, 0xD9):
        end = pos + 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
        yield pos, data[pos + 1], end
        pos = end


def _app1_xmp(xmp: bytes) -> bytes:
    body = _XMP_APP1_HEADER + xmp
    if len(body) + 2 > 0xFFFF:
        raise OverflowError("XMP too big for one segment")
    return b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body


def _mpf_entries(data: bytes):
    """(TIFF header offset, byte order, MP entry offset, entry count) of the primary's MPF."""
    for pos, marker, end in _jpeg_header_segments(data):
        if marker == 0xE2 and data[pos + 4:pos + 8] == b"MPF\0":
            tiff = pos + 8
            order = "big" if data[tiff:tiff + 2] == b"MM" else "little"
            ifd = tiff + int.from_bytes(data[tiff + 4:tiff + 8], order)
            for i in range(int.from_bytes(data[ifd:ifd + 2], order)):
                tag = ifd + 2 + 12 * i
                if int.from_bytes(data[tag:tag + 2], order) == 0xB002:
                    count = int.from_bytes(data[tag + 4:tag + 8], order) // 16
                    return tiff, order, tiff + int.from_bytes(data[tag + 8:tag + 12], order), count
    raise ValueError("the saved JPEG has no MPF index for its gain map")


def _add_gain_map_xmp(path: Path, fields: dict) -> None:
    """Add the Ultra HDR v1 `hdrgm` XMP next to the ISO 21496-1 metadata libvips writes.

    Android 14, older Chrome and older editors read only the XMP. The gain map
    image gets the hdrgm values, the primary gets the Container directory, and
    the MPF index is rewritten for the new sizes. A primary whose XMP is too big
    to grow stays ISO-only.
    """
    data = path.read_bytes()
    tiff, order, entries, count = _mpf_entries(data)
    if count < 2:
        raise ValueError("the saved JPEG's MPF index lists no gain map")

    def entry(i, field):
        at = entries + 16 * i + 4 + 4 * field
        return int.from_bytes(data[at:at + 4], order)

    map_start = tiff + entry(1, 1)
    map_end = map_start + entry(1, 0)
    gain_map = data[map_start:map_end]
    if gain_map[:2] != b"\xff\xd8":
        raise ValueError("the MPF index doesn't point at the gain map")

    def per_channel(name, value, log):
        values = list(value) if isinstance(value, (list, tuple)) else [value]
        if log:
            if min(values) <= 0:
                raise ValueError(f"gain map {name} isn't positive")
            values = [math.log2(v) for v in values]
        text = [f"{v:.6g}" for v in values]
        if len(set(text)) == 1:
            return f' hdrgm:{name}="{text[0]}"', ""
        items = "".join(f"<rdf:li>{t}</rdf:li>" for t in text)
        return "", f"<hdrgm:{name}><rdf:Seq>{items}</rdf:Seq></hdrgm:{name}>"

    attributes, elements = [], []
    for name, field, log in (
        ("GainMapMin", "gainmap-min-content-boost", True),
        ("GainMapMax", "gainmap-max-content-boost", True),
        ("Gamma", "gainmap-gamma", False),
        ("OffsetSDR", "gainmap-offset-sdr", False),
        ("OffsetHDR", "gainmap-offset-hdr", False),
        ("HDRCapacityMin", "gainmap-hdr-capacity-min", True),
        ("HDRCapacityMax", "gainmap-hdr-capacity-max", True),
    ):
        if field not in fields:
            raise ValueError(f"libvips gave no {field}")
        attribute, element = per_channel(name, fields[field], log)
        attributes.append(attribute)
        elements.append(element)
    rdf = '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    body = "".join(elements)
    description = (f'<rdf:Description rdf:about="" {_HDRGM_NS} hdrgm:Version="1.0"'
                   f'{"".join(attributes)} hdrgm:BaseRenditionIsHDR="False"'
                   + (f">{body}</rdf:Description>" if body else "/>"))
    map_xmp = f'<x:xmpmeta xmlns:x="adobe:ns:meta/">{rdf}{description}</rdf:RDF></x:xmpmeta>'
    gain_map = gain_map[:2] + _app1_xmp(map_xmp.encode("utf-8")) + gain_map[2:]

    container = (
        f'<rdf:Description rdf:about="" {_HDRGM_NS}'
        ' xmlns:Container="http://ns.google.com/photos/1.0/container/"'
        ' xmlns:Item="http://ns.google.com/photos/1.0/container/item/" hdrgm:Version="1.0">'
        '<Container:Directory><rdf:Seq>'
        '<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/></rdf:li>'
        '<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="GainMap" Item:Mime="image/jpeg"'
        f' Item:Length="{len(gain_map)}"/></rdf:li>'
        '</rdf:Seq></Container:Directory></rdf:Description>'
    ).encode("utf-8")
    primary = data[:map_start]
    segments = list(_jpeg_header_segments(primary))
    old = next(((s, e) for s, m, e in segments
                if m == 0xE1 and primary[s + 4:s + 4 + len(_XMP_APP1_HEADER)] == _XMP_APP1_HEADER), None)
    try:
        if old is not None:
            xmp = primary[old[0] + 4 + len(_XMP_APP1_HEADER):old[1]]
            close = xmp.rfind(b"</rdf:RDF>")
            if close < 0:
                return
            primary = (primary[:old[0]] + _app1_xmp(xmp[:close] + container + xmp[close:])
                       + primary[old[1]:])
        else:
            at = next((s for s, m, _e in segments if m not in (0xE0, 0xE1)), segments[0][0] if segments else 2)
            new = f'<x:xmpmeta xmlns:x="adobe:ns:meta/">{rdf}'.encode("utf-8") + container + b"</rdf:RDF></x:xmpmeta>"
            primary = primary[:at] + _app1_xmp(new) + primary[at:]
    except OverflowError:
        return

    tiff, order, entries, _count = _mpf_entries(primary)
    patched = bytearray(primary)
    for at, value in ((entries + 4, len(primary)), (entries + 16 + 4, len(gain_map)),
                      (entries + 16 + 8, len(primary) - tiff)):
        patched[at:at + 4] = value.to_bytes(4, order)
    path.write_bytes(bytes(patched) + gain_map + data[map_end:])


# How Google and Adobe, Apple, and the ISO standard mark the map in a JPEG.
HDR_LAYER_MARK = re.compile(
    rb"ns\.adobe\.com/hdr-gain-map/1\.0/|HDRGainMap|urn:iso:std:iso:ts:21496:-1\0")


def _pictures_left_out(img: Image.Image, src: Path) -> str:
    """Say what a single-picture output leaves out of a freshly opened file."""
    pictures = _picture_count(img)
    if pictures > 1:
        return f"1 of {pictures} frames written"
    sizes = len(img.info.get("sizes") or ())
    if img.format == "CUR":
        # Pillow only shows the largest cursor. The file's header has the count.
        with open(src, "rb") as fp:
            sizes = int.from_bytes(fp.read(6)[4:6], "little")
    if sizes > 1:
        return f"1 of {sizes} icon sizes written"
    return "the motion photo's video was left out" if _has_motion_video(img, src) else ""


def count_frames(src: Path) -> int:
    """Return number of frames / sub-images in a source file.

    Multi-frame containers: animated WebP, animated AVIF / .avifs, animated GIF,
    APNG, multi-page TIFF, HEIC image sequences. RAW / QOI / JPEG / single-frame
    PNG return 1.
    """
    suffix = src.suffix.lower()
    # pillow-jxl reads JPEG XL animations as one frame, and decodes the whole
    # file to say so.
    if suffix in RAW_EXTS or suffix in QOI_EXTS or suffix in JXL_EXTS:
        return 1
    if suffix in WEBP_EXTS and (frames := _webp_frame_count(src)):
        return frames
    try:
        with _open_picture(src) as img:
            return _picture_count(img)
    except Exception:
        return 1


# ── Metadata Operations (Part 2/2: presence, report, sidecar ingestion) ──────
# Part 1 (STRIP_PRESETS, _strip_exif_fields, _run_exiftool_copy) is above the
# PyQt6 imports near the format-specific constants.

METADATA_KINDS = ("exif", "icc", "xmp", "iptc", "makernotes", "c2pa")


def _file_contains_marker(path: Path | None, marker: bytes, limit: int = 2 * 1024 * 1024) -> bool:
    if path is None:
        return False
    try:
        with path.open("rb") as fp:
            return marker.lower() in fp.read(limit).lower()
    except OSError:
        return False


def _metadata_presence_from_image(
    img: Image.Image | None,
    meta: dict | None = None,
    path: Path | None = None,
) -> dict[str, bool]:
    meta = meta or {}
    info = getattr(img, "info", {}) if img is not None else {}
    presence = {kind: False for kind in METADATA_KINDS}
    exif_obj = None
    try:
        exif_obj = img.getexif() if img is not None else None
    except Exception:
        exif_obj = None
    presence["exif"] = bool(meta.get("exif") or info.get("exif") or exif_obj)
    presence["icc"] = bool(meta.get("icc_profile") or info.get("icc_profile"))
    presence["xmp"] = bool(
        meta.get("xmp") or info.get("xmp") or info.get("XML:com.adobe.xmp")
    )
    presence["iptc"] = bool(meta.get("iptc") or info.get("iptc") or info.get("photoshop"))
    maker = meta.get("makernotes")
    if not maker and exif_obj:
        try:
            maker = exif_obj.get(0x927C)  # MakerNote
        except Exception:
            maker = None
    presence["makernotes"] = bool(maker)
    presence["c2pa"] = (
        bool(meta["c2pa"])
        if "c2pa" in meta
        else _file_contains_marker(path, b"c2pa")
    )
    return presence


def _metadata_presence_from_path(path: Path | None) -> dict[str, bool]:
    if path is None or not path.exists():
        return {kind: False for kind in METADATA_KINDS}
    try:
        with _open_picture(path) as img:
            return _metadata_presence_from_image(img, path=path)
    except Exception:
        return {
            **{kind: False for kind in METADATA_KINDS},
            "c2pa": _file_contains_marker(path, b"c2pa"),
        }


def _finalize_metadata_report(result: ConvertResult, after: dict[str, bool],
                              preserve_metadata: bool, src: Path | None = None,
                              dst: Path | None = None):
    before = result.metadata_report.get("before") or {kind: False for kind in METADATA_KINDS}
    dropped = [kind for kind in METADATA_KINDS if before.get(kind) and not after.get(kind)]

    c2pa_result = None
    if before.get("c2pa") and src and (HAS_C2PA_PYTHON or C2PATOOL_PATH):
        c2pa_result = _verify_c2pa(src)

    result.metadata_report = {
        "before": before,
        "after": after,
        "dropped": dropped,
        "preserve_requested": bool(preserve_metadata),
    }
    if c2pa_result:
        result.metadata_report["c2pa_verification"] = c2pa_result
    if preserve_metadata and dropped:
        result.warnings.append("metadata dropped: " + ", ".join(dropped))


# LibRaw and libjxl are native code. A damaged file can crash them or keep
# them busy forever, so they run in helper processes and a bad file fails alone.
ISOLATE_DECODERS = os.environ.get("IMGCONVERTER_DECODE_IN_PROCESS", "") != "1"
DECODE_HELPER_SECONDS = 180.0
DECODE_HELPER_MIN_MEMORY = 2 << 30
_DECODE_HELPERS: list = []
_DECODE_HELPERS_LOCK = threading.Lock()


class _DecoderStopped(RuntimeError):
    """A helper process died while it decoded a file."""


def _cap_own_memory(limit: int) -> None:
    """Make allocations past ``limit`` bytes fail in this process."""
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        return
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    job = kernel32.CreateJobObjectW(None, None)
    limits = Extended()
    limits.BasicLimitInformation.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    limits.ProcessMemoryLimit = limit
    if not (
        job
        and kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _decode_helper_main(conn, limit: int) -> None:
    """A helper process: run one decode at a time until the pipe closes."""
    try:
        _cap_own_memory(limit)
    except (OSError, ValueError) as exc:
        # The cap is a safety net. Decoding still works without it.
        print(f"[decoder] memory cap not set: {exc}", file=sys.stderr)
    while True:
        try:
            request = conn.recv()
        except (EOFError, OSError):
            return
        func, args = request
        try:
            header, data = func(*args)
        except Exception as exc:
            kinds = [kind.__name__ for kind in type(exc).__mro__]
            conn.send(("error", kinds, str(exc) or kinds[0]))
            continue
        conn.send(("ok", header))
        conn.send_bytes(data)


class _DecodeHelper:
    def __init__(self, limit: int):
        context = multiprocessing.get_context("spawn")
        self.limit = limit
        self.conn, child = context.Pipe()
        self.process = context.Process(
            target=_decode_helper_main, args=(child, limit), daemon=True,
            name="imgconverter-decoder",
        )
        self.process.start()
        child.close()

    def stop(self) -> None:
        self.conn.close()
        if self.process.is_alive():
            self.process.kill()
        self.process.join(5)


def _rebuilt_error(kinds: list, text: str, limit: int) -> Exception:
    """The helper's error as the same kind of exception, where that's possible."""
    import builtins
    if "DecodeResourceLimitError" in kinds:
        return DecodeResourceLimitError(text)
    if "MemoryError" in kinds:
        return DecodeResourceLimitError(
            f"max-decoded-bytes exceeded: decoding needed more than {limit >> 20:,} MB")
    if "UnidentifiedImageError" in kinds:
        return UnidentifiedImageError(text)
    for name in kinds:
        kind = getattr(builtins, name, None)
        if isinstance(kind, type) and issubclass(kind, Exception):
            try:
                return kind(text)
            except TypeError:
                continue
    return RuntimeError(text)


def _run_in_decoder_helper(func, args: tuple, limit: int, seconds: float, what: str):
    """Run ``func(*args)`` in a helper; it returns ``(header, bytes)``."""
    helper = None
    with _DECODE_HELPERS_LOCK:
        for at, idle in enumerate(_DECODE_HELPERS):
            if idle.limit == limit and idle.process.is_alive():
                helper = _DECODE_HELPERS.pop(at)
                break
    if helper is None:
        try:
            helper = _DecodeHelper(limit)
        except OSError as exc:
            print(f"[decoder] no helper process ({exc}); decoding {what} here", file=sys.stderr)
            return func(*args)
    keep = False
    try:
        try:
            helper.conn.send((func, args))
            reply = helper.conn.recv() if helper.conn.poll(seconds) else None
            data = helper.conn.recv_bytes() if reply and reply[0] == "ok" else b""
        except (EOFError, OSError):
            helper.process.join(5)
            code = helper.process.exitcode
            shown = f"{code:#x}" if isinstance(code, int) and code > 255 else code
            raise _DecoderStopped(
                f"the decoder stopped unexpectedly on {what} (exit code {shown})") from None
        if reply is None:
            raise DecodeResourceLimitError(
                f"max-decode-seconds exceeded: {what} was still decoding after {seconds:g}s, "
                "so it was stopped")
        if reply[0] == "error":
            keep = "MemoryError" not in reply[1]
            raise _rebuilt_error(reply[1], reply[2], limit)
        keep = True
        return reply[1], data
    finally:
        if keep:
            with _DECODE_HELPERS_LOCK:
                _DECODE_HELPERS.append(helper)
        else:
            helper.stop()


def _decode_isolated(func, src: str, policy: "DecodeResourcePolicy"):
    """Run a native decoder in a helper process unless this is already a child."""
    if not ISOLATE_DECODERS or multiprocessing.parent_process() is not None:
        return func(src, policy)
    seconds = policy.max_decode_seconds if policy.max_decode_seconds > 0 else DECODE_HELPER_SECONDS
    limit = max(DECODE_HELPER_MIN_MEMORY, 3 * policy.max_decoded_bytes + (512 << 20))
    return _run_in_decoder_helper(func, (src, policy), limit, seconds, Path(src).name)


def _decode_raw_pixels(src: str, policy: "DecodeResourcePolicy"):
    """Develop a RAW file. Returns ``(header, pixel bytes)``."""
    started_at = time.perf_counter()
    raw = None
    try:
        raw = rawpy.imread(src)
        width = height = None
        sizes = getattr(raw, "sizes", None)
        if sizes is not None:
            width = getattr(sizes, "width", None)
            height = getattr(sizes, "height", None)
        if not width or not height:
            raw_shape = getattr(getattr(raw, "raw_image", None), "shape", ())
            if len(raw_shape) >= 2:
                height, width = raw_shape[:2]
        if width and height:
            _check_decode_resource_budget(
                (int(width), int(height)), "RGB", 1, policy, started_at,
            )
        # rawpy's default curve is BT.709's. Everything after this treats
        # the pixels as sRGB, so they need its curve.
        rgb = raw.postprocess(use_camera_wb=True, output_bps=8, gamma=(2.4, 12.92))
    finally:
        if raw is not None:
            raw.close()
    return ("RGB", (int(rgb.shape[1]), int(rgb.shape[0])), {}, {}, None), rgb.tobytes()


SVG_DPI = 96   # an SVG's own size
PDF_DPI = 150  # PDF pages, unless --render-dpi says otherwise
MAX_RENDER_DPI = 2400


def _render_svg_pixels(src: str, policy: "DecodeResourcePolicy"):
    """Draw an SVG with its transparency, at its own size or at ``policy.render_dpi``."""
    import resvg_py

    started_at = time.perf_counter()
    zoom = policy.render_dpi / SVG_DPI if policy.render_dpi else None
    drawn = resvg_py.svg_to_bytes(svg_path=src, zoom=zoom)
    with Image.open(io.BytesIO(bytes(drawn)), formats=["PNG"]) as img:
        img = img.convert("RGBA")
    _check_decode_resource_budget(img.size, img.mode, 1, policy, started_at)
    return ("RGBA", img.size, {}, {}, "SVG"), img.tobytes()


def _pdf_page_count(src: str, policy: "DecodeResourcePolicy"):
    import pypdfium2

    pdf = pypdfium2.PdfDocument(src)
    try:
        return (len(pdf),), b""
    finally:
        pdf.close()


def _render_pdf_page(src: str, policy: "DecodeResourcePolicy", page: int = 0):
    """Draw one PDF page on white at ``policy.render_dpi`` (150 by default)."""
    import pypdfium2

    started_at = time.perf_counter()
    scale = (policy.render_dpi or PDF_DPI) / 72
    pdf = pypdfium2.PdfDocument(src)
    try:
        sheet = pdf[page]
        width, height = sheet.get_size()
        _check_decode_resource_budget(
            (max(1, round(width * scale)), max(1, round(height * scale))), "RGB", 1, policy, started_at)
        img = sheet.render(scale=scale).to_pil().convert("RGB")
    finally:
        pdf.close()
    return ("RGB", img.size, {}, {}, "PDF"), img.tobytes()


class _PdfPages(Image.Image):
    """A PDF's pages as the frames of one picture; each is drawn in the decoder helper when reached."""

    format = "PDF"
    format_description = "PDF document"

    def __init__(self, src: Path, policy: "DecodeResourcePolicy"):
        super().__init__()
        self._src, self._policy = str(src), policy
        self.filename, self.tile = self._src, []  # what code written for Pillow's file images reads
        (self.n_frames,), _ = _decode_isolated(_pdf_page_count, self._src, policy)
        if self.n_frames < 1:
            raise UnidentifiedImageError("the PDF has no pages")
        self.is_animated = self.n_frames > 1
        self._page = -1
        self.seek(0)

    def seek(self, frame: int) -> None:
        if not 0 <= frame < self.n_frames:
            raise EOFError("no more pages")
        if frame != self._page:
            header, data = _decode_isolated(
                functools.partial(_render_pdf_page, page=frame), self._src, self._policy)
            page = Image.frombytes(header[0], header[1], data)
            self.im, self._mode, self._size = page.im, page.mode, page.size
            self._page = frame

    def tell(self) -> int:
        return self._page


def _decode_picture_pixels(src: str, policy: "DecodeResourcePolicy"):
    """Decode a one-frame picture. Returns ``(None, b"")`` for animations."""
    started_at = time.perf_counter()
    with _open_picture(src) as img:
        if int(getattr(img, "n_frames", 1) or 1) > 1:
            return None, b""
        facts = _pixel_facts(img, Path(src))
        _enforce_decode_resource_policy(img, policy, started_at=started_at, load=True)
        info = {
            key: value for key, value in img.info.items()
            if isinstance(value, (bytes, str, int, float, bool, tuple, list, dict, type(None)))
        }
        return (img.mode, img.size, info, facts, img.format), img.tobytes()


def _open_image(
    src: Path, policy: DecodeResourcePolicy | None = None,
) -> tuple[Image.Image, dict]:
    """Open an image file, routing to the correct decoder.

    Returns (PIL Image, metadata_dict).
    metadata_dict contains 'exif', 'icc_profile', 'xmp' when available.
    """
    policy = _validate_decode_resource_policy(policy or DecodeResourcePolicy())
    started_at = time.perf_counter()
    suffix = src.suffix.lower()
    meta = {}

    if suffix in PLUGIN_DECODERS:
        opened = PLUGIN_DECODERS[suffix].open(src)
        if isinstance(opened, tuple):
            img, plugin_meta = opened
            meta = dict(plugin_meta or {})
        else:
            img = opened
        try:
            _enforce_decode_resource_policy(
                img, policy, started_at=started_at, load=True,
            )
        except Exception:
            close = getattr(img, "close", None)
            if callable(close):
                close()
            raise
        return img, meta

    if suffix in SVG_EXTS and HAS_RESVG:
        header, data = _decode_isolated(_render_svg_pixels, str(src), policy)
        img = Image.frombytes(header[0], header[1], data)
        img.format = "SVG"
        _enforce_decode_resource_policy(img, policy, started_at=started_at, load=True)
        return img, meta
    if suffix in PDF_EXTS and HAS_PDFIUM:
        return _PdfPages(src, policy), meta

    _check_declared_size(src, policy, started_at)
    if suffix in RAW_EXTS and HAS_RAWPY:
        header, data = _decode_isolated(_decode_raw_pixels, str(src), policy)
        img = Image.frombytes(header[0], header[1], data)
        _enforce_decode_resource_policy(img, policy, started_at=started_at, load=True)
        # RAW files don't carry EXIF through rawpy — metadata not available
        return img, meta

    img = None
    if suffix in JXL_EXTS and HAS_JXL:
        header, data = _decode_isolated(_decode_picture_pixels, str(src), policy)
        if header is not None:
            mode, size, info, facts, kind = header
            img = Image.frombytes(mode, size, data)
            img.info.update(info)
            img.format = kind
            meta.update(facts)
    decoded = img is not None
    # Everything else goes through Pillow (+ plugins: pillow-heif, pillow-jxl)
    if img is None:
        img = _open_picture(src)
    try:
        if not decoded:
            meta.update(_pixel_facts(img, src))
            # Image.open() is lazy; load() makes the policy cover the actual
            # decompression rather than only the container header.
            _enforce_decode_resource_policy(img, policy, started_at=started_at, load=True)

        # Extract metadata from Pillow's info dict
        if exif := _exif_from_image(img):
            meta["exif"] = exif
        if icc := img.info.get("icc_profile"):
            meta["icc_profile"] = icc
        if xmp := img.info.get("xmp") or img.info.get("XML:com.adobe.xmp"):
            meta["xmp"] = xmp
        elif suffix in JXL_EXTS:
            packet, packed = _jxl_xmp(src)
            if packet:
                meta["xmp"] = packet
            elif packed:
                meta["xmp_packed"] = True
        if iptc := img.info.get("iptc") or img.info.get("photoshop"):
            meta["iptc"] = iptc
        if img.format == "PNG" and (text := _png_text_chunks(src)):
            meta["png_text"] = text
        try:
            maker = img.getexif().get(0x927C)
            if maker:
                meta["makernotes"] = maker
        except Exception:
            pass
        meta["c2pa"] = _file_contains_marker(src, b"c2pa")

        _check_decode_resource_budget(
            img.size, img.mode, max(1, int(getattr(img, "n_frames", 1) or 1)),
            policy, started_at,
        )
        return img, meta
    except Exception:
        img.close()
        raise


def _estimated_raw_bytes(img: Image.Image) -> int:
    """Estimate uncompressed image payload size for TIFF container selection."""
    w, h = img.size
    bits_per_channel = 16 if img.mode in ("I;16", "I;16L", "I;16B") else 8
    return w * h * len(img.getbands()) * bits_per_channel // 8


def _requires_bigtiff(img: Image.Image) -> bool:
    return _estimated_raw_bytes(img) > 4 * 1024 * 1024 * 1024


def _resize_image(img: Image.Image, opts: ConvertOptions, result: ConvertResult) -> Image.Image:
    w, h = img.size
    if opts.resize_mode == "max_dim" and opts.resize_value > 0:
        if max(w, h) <= opts.resize_value:
            _warn(result, f"Already smaller than {opts.resize_value}px ({w}x{h}), resize skipped")
            return img
        if w >= h:
            size = opts.resize_value, max(1, int(h * (opts.resize_value / w)))
        else:
            size = max(1, int(w * (opts.resize_value / h))), opts.resize_value
    elif opts.resize_mode == "scale" and opts.resize_value != 100:
        factor = opts.resize_value / 100
        size = max(1, int(w * factor)), max(1, int(h * factor))
    else:
        return img
    # Palette pixels can't be blended, so they'd come out jagged.
    return _plain_channels(img).resize(size, Image.Resampling.LANCZOS)


def _editable(img: Image.Image, meta: dict, result: ConvertResult) -> Image.Image:
    """RGB or RGBA, which edits, padding and watermarks work on."""
    profile = meta.get("icc_profile")
    if img.mode in ("CMYK", "LAB") or (profile and _profile_space(profile) != "RGB"):
        img = _to_srgb(img, meta, result)
    img = _plain_channels(_reduce_depth(img))
    if img.mode in ("RGB", "RGBA"):
        return img
    return img.convert("RGBA" if img.mode == "LA" else "RGB")


def _transform_image(
    img: Image.Image, meta: dict, opts: ConvertOptions, result: ConvertResult,
    src: Path | None = None,
) -> tuple[Image.Image, bool, bool]:
    """Make every requested change to one picture, in order.

    ``meta`` always names the colors the returned picture is in. The second
    value says if any pixel changed, the third if the picture itself has
    see-through parts (transparent padding doesn't count).
    """
    if "transparency" in img.info:
        # One color stands for clear. Blending would lose track of it.
        if img.mode in ("1", "L", "RGB"):
            img = img.convert("RGBA" if img.mode == "RGB" else "LA")
        elif img.mode.startswith("I;16") and has_transparency(img):
            img = _reduce_depth(img)
    img = _level_gray(img, meta)
    _check_profile(img, meta, result)
    original = img

    wants_tone_map = bool(opts.tone_map) and opts.tone_map != "none"
    if transfer := _detect_hdr(meta):
        if wants_tone_map:
            img = _tone_map_hdr(img, opts.tone_map, transfer, _color_code(meta)[0], src)
            meta.pop("icc_profile", None)
            if opts.icc_override:
                meta["icc_profile"] = _srgb_profile()  # so the next step converts from it
            _warn(result, f"hdr: detected {transfer}; tone-mapped with {opts.tone_map} curve")
        else:
            _warn(result, f"hdr: this picture is stored as HDR ({transfer.upper()}), so it will "
                          "look pale. Turn on tone mapping to fix that")
    elif wants_tone_map and meta.get("bit_depth", 8) > 8:
        _warn(result, "tone-map: skipped, because the picture isn't stored as HDR (PQ or HLG)")

    # --srgb wins if both are requested.
    if opts.icc_override and not opts.convert_to_srgb:
        try:
            img = _use_profile(img, meta, opts.icc_override, result)
            _warn(result, f"icc-override: embedded {opts.icc_override}")
        except Exception as e:
            _warn(result, f"icc-override failed: {e}")
    if opts.convert_to_srgb:
        img = _to_srgb(img, meta, result)

    img = _resize_image(img, opts, result)

    # Editing layer (folded in from ImageForge): adjustments, effects, colored
    # border. After the resize so effects match output pixels.
    if _has_edits(opts):
        img = _apply_edits(_editable(img, meta, result), opts)
        _warn(result, "edit: applied image adjustments")

    see_through = has_transparency(img)
    if opts.canvas:
        spec = opts.canvas_bg or "transparent"
        img, color = _match_color(_editable(img, meta, result), meta, _parse_color(spec), result)
        img = _apply_canvas(img, opts.canvas, color)
        _warn(result, f"canvas: padded to {opts.canvas[0]}x{opts.canvas[1]} on {spec}")

    if opts.watermark:
        try:
            img = _apply_watermark(
                _editable(img, meta, result), opts.watermark, _resource_policy_from_options(opts))
            _warn(result, f"watermark: applied ({opts.watermark.split('|')[0][:40]})")
        except DecodeResourceLimitError:
            raise
        except Exception as e:
            _warn(result, f"watermark failed: {e}")

    return img, img is not original, see_through


def _jxl_quality(quality: int) -> dict:
    """The JPEG XL writer refuses quality 100 unless it's asked for lossless."""
    return {"lossless": True} if quality >= 100 else {"quality": quality}


def _multiframe_save_kwargs(
    frame: Image.Image,
    fmt_pil: str,
    meta: dict,
    opts: ConvertOptions,
    result: ConvertResult,
    src: Path,
) -> dict:
    _forget_image_info(frame)
    save_kwargs = _metadata_save_args(fmt_pil, meta)

    if fmt_pil == "JPEG":
        save_kwargs["quality"] = opts.jpeg_quality
        save_kwargs["subsampling"] = 2 if opts.chroma_subsampling else 0
        save_kwargs["optimize"] = True
        if opts.progressive_jpeg:
            save_kwargs["progressive"] = True
    elif fmt_pil == "PNG":
        save_kwargs["optimize"] = True
        save_kwargs["compress_level"] = opts.png_compress_level
    elif fmt_pil == "WEBP":
        if opts.lossless_webp:
            save_kwargs["lossless"] = True
        else:
            save_kwargs["quality"] = opts.jpeg_quality
        save_kwargs["method"] = 4
    elif fmt_pil == "HTJ2K":
        save_kwargs = {"quality": opts.jpeg_quality}
    elif fmt_pil == "TIFF":
        if opts.tiff_compression == "lzw":
            save_kwargs["compression"] = "tiff_lzw"
        elif opts.tiff_compression == "deflate":
            save_kwargs["compression"] = "tiff_deflate"
        if _requires_bigtiff(frame):
            save_kwargs["big_tiff"] = True
    elif fmt_pil == "AVIF":
        save_kwargs["quality"] = opts.jpeg_quality
        save_kwargs["speed"] = opts.avif_speed
        codec, note = _usable_avif_codec(opts.avif_codec)
        if codec:
            save_kwargs["codec"] = codec
        if note:
            _warn(result, note)
    elif fmt_pil == "JXL":
        save_kwargs.update(_jxl_quality(opts.jpeg_quality), effort=7)

    if opts.dpi and fmt_pil in ("JPEG", "PNG", "TIFF"):
        save_kwargs["dpi"] = opts.dpi

    if opts.quality_mode and fmt_pil in ("JPEG", "WEBP", "AVIF", "JXL"):
        mode_name, target_val = opts.quality_mode
        save_kwargs.pop("lossless", None)
        best_q, _, _ = _binary_search_quality(frame, fmt_pil, target_val, mode_name, save_kwargs)
        save_kwargs["quality"] = best_q

    return save_kwargs


def _file_stem(src: Path, prefix: str, suffix: str) -> str:
    """The source's name between the chosen prefix and suffix."""
    prefix, suffix = (_FORBIDDEN_IN_NAMES.sub("-", part) for part in (prefix, suffix))
    return prefix + src.stem + suffix


def _multiframe_output_path(
    src: Path,
    dest_dir: Path,
    ext: str,
    opts: ConvertOptions,
    seq: int,
    size: tuple[int, int],
    pad_width: int | None,
    result: ConvertResult,
) -> Path:
    """Build the final name of one frame, or of the whole animation.

    ``pad_width`` is the page number's width; None means a single output file.
    """
    if pad_width is None:
        page = ""
    elif src.suffix.lower() in PDF_EXTS:
        page = f"-p{seq:0{pad_width}d}"
    else:
        page = f".{seq:0{pad_width}d}"
    if opts.name_template:
        out_path, notes = _path_from_template(
            opts, src, dest_dir, size, result.format, ext, seq, page)
        for note in notes:
            _warn(result, note)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        return out_path
    return dest_dir / f"{_file_stem(src, opts.prefix, opts.suffix)}{page}{ext}"


def _mark_webp_transparency(path: Path) -> None:
    """Say in an animation's header that it has clear areas.

    The encoder crops clear borders off each frame. When nothing clear is left
    inside, it doesn't mention them, and viewers paint the borders black.
    """
    with open(path, "r+b") as fp:
        head = fp.read(21)
        if head[8:16] == b"WEBPVP8X" and not head[20] & 0x10:
            fp.seek(20)
            fp.write(bytes([head[20] | 0x10]))


def _convert_animated_or_sequence(
    src: Path,
    output_dir: Path,
    fmt: str,
    extract_frames: bool,
    base_dir: Path | None = None,
    preserve_structure: bool = False,
    jpeg_quality: int = 92,
    strip_metadata: bool = False,
    opts: ConvertOptions | None = None,
) -> ConvertResult:
    """Multi-frame / sequence handling.

    extract_frames=True : export every frame as {stem}.{seq:###}.{ext}
    extract_frames=False: try to preserve the animation in a multi-frame
                          output format (GIF/WebP/APNG/animated AVIF).
                          Falls back to first-frame-only when target can't
                          carry animation.
    """
    if opts is None:
        opts = ConvertOptions(
            fmt=fmt,
            jpeg_quality=jpeg_quality,
            preserve_metadata=not strip_metadata,
            preserve_structure=preserve_structure,
            base_dir=base_dir,
        )
    if "all" in opts.strip_fields:
        opts = replace(opts, preserve_metadata=False)
    fmt = opts.fmt
    jpeg_quality = opts.jpeg_quality
    preserve_structure = opts.preserve_structure
    base_dir = opts.base_dir
    policy = _resource_policy_from_options(opts)

    t0 = time.perf_counter()
    result = ConvertResult(
        src=src,
        size_before=src.stat().st_size,
        format=str(fmt).lower(),
        backend=str(opts.backend).lower(),
    )
    _journal_transition(opts, src, "converting", result=result)
    work_dir: Path | None = None
    keep_reason = ""
    in_place = opts.in_place
    source_before = _file_fingerprint(src)
    try:
        if in_place:
            dest_dir = src.parent
        else:
            dest_dir = _structured_output_dir(src, output_dir, preserve_structure, base_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Frames are written here and only get their real names once every one
        # of them is finished and checked.
        work_dir = _new_temp_folder(dest_dir)
        frames_ready: list[tuple[Path, Path]] = []
        already_there: list[Path] = []

        from PIL import ImageSequence
        ext_map = {"jpeg": ".jpg", "png": ".png", "webp": ".webp",
                   "avif": ".avif", "tiff": ".tiff", "jxl": ".jxl", "htj2k": ".j2c"}
        fmt_pil = {"jpeg": "JPEG", "png": "PNG", "webp": "WEBP",
                   "avif": "AVIF", "tiff": "TIFF", "jxl": "JXL", "htj2k": "HTJ2K"}.get(fmt, "JPEG")
        if fmt_pil == "HTJ2K" and _htj2k_codec() is None:
            raise RuntimeError(HTJ2K_MISSING)
        result.format = fmt_pil.lower()
        ext = ext_map.get(fmt, ".jpg")

        _check_declared_size(src, policy, t0)
        pdf = src.suffix.lower() in PDF_EXTS and HAS_PDFIUM
        extract_frames = extract_frames or pdf
        with (_PdfPages(src, policy) if pdf else _open_picture(src)) as img:
            # Animated output keeps every frame in memory, so its header
            # estimate includes the complete frame set. Extraction writes one
            # frame at a time and is bounded by the per-frame estimate below.
            preserve_all_frames = not extract_frames and fmt_pil in ("WEBP", "GIF", "PNG")
            _enforce_decode_resource_policy(
                img, policy, started_at=t0,
                include_all_frames=preserve_all_frames,
            )
            result.dimensions_in = tuple(map(int, img.size))
            meta = {}
            if exif := _exif_from_image(img):
                meta["exif"] = exif
            if icc := img.info.get("icc_profile"):
                meta["icc_profile"] = icc
            if xmp := img.info.get("xmp") or img.info.get("XML:com.adobe.xmp"):
                meta["xmp"] = xmp

            result.metadata_report = {
                "before": _metadata_presence_from_image(img, meta, src),
                "after": {kind: False for kind in METADATA_KINDS},
                "dropped": [],
                "preserve_requested": bool(opts.preserve_metadata),
            }
            meta = _output_metadata(
                meta, opts, result,
                groups=opts.strip_fields if opts.preserve_metadata else frozenset({"all"}),
            )
            def prepare(frame: Image.Image) -> tuple[Image.Image, dict]:
                """Load, change and convert one frame, which may have its own colors."""
                frame_meta = {**meta, **_pixel_facts(frame, src)}
                _enforce_decode_resource_policy(frame, policy, started_at=t0, load=True)
                frame = frame.copy()
                _forget_image_info(frame)
                frame, _changed, _see_through = _transform_image(frame, frame_meta, opts, result)
                frame = _fit_for_format(frame, frame_meta, fmt_pil, result, opts.background)
                if not opts.preserve_metadata:
                    frame = _drop_profile(frame, frame_meta, result)
                return frame, frame_meta

            n = getattr(img, "n_frames", 1)
            if extract_frames or fmt_pil not in ("WEBP", "GIF", "PNG"):
                pad_width = len(str(n)) if pdf else max(3, len(str(n)))
                for i, frame in enumerate(ImageSequence.Iterator(img), start=1):
                    frame_save, frame_meta = prepare(frame)
                    dst = _multiframe_output_path(
                        src, dest_dir, ext, opts, i, frame_save.size, pad_width, result,
                    )
                    if opts.skip_existing and dst.exists():
                        already_there.append(dst)
                        continue
                    if i == 1:
                        _journal_transition(
                            opts, src, "prepared", output=dst, temp=work_dir, result=result,
                        )
                    save_kwargs = _multiframe_save_kwargs(
                        frame_save, fmt_pil, frame_meta, opts, result, src,
                    )
                    temp = work_dir / f"{i}{ext}"
                    _save_image(frame_save, temp, fmt_pil, save_kwargs, result)
                    size = _verify_output(temp, frame_save.size)
                    if result.dimensions_out is None:
                        result.dimensions_out = size
                    frames_ready.append((temp, dst))
                if already_there:
                    keep_reason = f"{len(already_there)} of {n} frames already existed"
                elif len(frames_ready) != n:
                    keep_reason = f"{len(frames_ready)} of {n} frames written"
                result.warnings.append(
                    f"multi-frame: exported {len(frames_ready) + len(already_there)} "
                    f"frames as {pad_width}-digit sequence"
                )
            else:
                frames = []
                metas = []
                durations = []
                default_duration = img.info.get("duration", 100)
                for source_frame in ImageSequence.Iterator(img):
                    frame, frame_meta = prepare(source_frame)
                    frames.append(frame)
                    metas.append(frame_meta)
                    frame_info = getattr(source_frame, "info", {}) or {}
                    raw_duration = frame_info.get("duration", default_duration)
                    try:
                        duration = max(0, int(raw_duration or 0))
                    except (TypeError, ValueError, OverflowError):
                        duration = 100
                    durations.append(duration)
                if len({frame_meta.get("icc_profile") for frame_meta in metas}) > 1:
                    # The file has room for one profile.
                    frames = [_to_srgb(frame, frame_meta, result)
                              for frame, frame_meta in zip(frames, metas)]
                if fmt_pil == "PNG" and len({frame.mode for frame in frames}) > 1:
                    # Pillow's APNG writer requires compatible frame modes. GIF
                    # inputs commonly expose a palette first frame followed by
                    # RGB frames, so normalize the sequence before saving.
                    has_alpha = any(
                        frame.mode in ("RGBA", "LA", "PA")
                        or "transparency" in frame.info
                        for frame in frames
                    )
                    output_mode = "RGBA" if has_alpha else "RGB"
                    frames = [
                        frame if frame.mode == output_mode
                        else _reduce_depth(frame).convert(output_mode)
                        for frame in frames
                    ]
                dst = _multiframe_output_path(
                    src, dest_dir, ext, opts, 1, frames[0].size, None, result,
                )
                if (opts.skip_existing and dst.exists()
                        and not (in_place and _same_resolved_path(dst, src))):
                    result.skipped = True
                    result.dst = dst
                    result.size_after = dst.stat().st_size
                    result.elapsed = time.perf_counter() - t0
                    _journal_transition(opts, src, "skipped", output=dst, result=result)
                    return result
                _journal_transition(
                    opts, src, "prepared", output=dst, temp=work_dir, result=result,
                )
                save_kwargs = {"save_all": True,
                                "append_images": frames[1:] if len(frames) > 1 else [],
                                "duration": durations or [100],
                                "loop": img.info.get("loop", 0)}
                save_kwargs.update(_multiframe_save_kwargs(
                    frames[0], fmt_pil, metas[0], opts, result, src,
                ))
                temp = work_dir / f"animation{ext}"
                frames[0].save(str(temp), fmt_pil, **save_kwargs)
                if fmt_pil == "WEBP" and any(map(has_transparency, frames)):
                    _mark_webp_transparency(temp)
                result.dimensions_out = _verify_output(temp, frames[0].size)
                frames_ready.append((temp, dst))
                if len(frames) != n:
                    keep_reason = f"{len(frames)} of {n} frames written"
                else:
                    keep_reason = _missing_frames(temp, frames)
                result.warnings.append(f"multi-frame: animated {fmt_pil} with {len(frames)} frames")

        # The source is closed from here on, so Windows can move it.
        result.size_after = sum(
            path.stat().st_size for path in [temp for temp, _dst in frames_ready] + already_there
        )
        if (opts.only_if_smaller_pct is not None and opts.only_if_smaller_pct > 0
                and frames_ready and result.size_before > 0
                and result.size_after / result.size_before
                > (100.0 - opts.only_if_smaller_pct) / 100.0):
            result.skipped = True
            result.warnings.append("only-if-smaller: multi-frame output discarded, keeping original")
        elif frames_ready:
            _finalize_metadata_report(
                result,
                _metadata_presence_from_path(frames_ready[0][0]),
                opts.preserve_metadata,
                src=src,
            )
            if len(frames_ready) == 1:
                temp, dst = frames_ready[0]
                published = [_commit_output(
                    temp, dst, src, result, in_place=in_place, keep_reason=keep_reason,
                    source_before=source_before, keep_dates=opts.keep_dates,
                )]
            else:
                for temp, _dst in frames_ready:
                    _flush_to_disk(temp)
                    if opts.keep_dates:
                        _copy_file_dates(src, temp, result)
                published = _publish_frames(frames_ready)
                result.written.extend(published)
            outputs = sorted(already_there + published)
            result.dst = outputs[0]
            result.success = True
            result.elapsed = time.perf_counter() - t0
            _settle_source(
                opts, src, result, outputs, in_place=in_place, keep_reason=keep_reason,
                source_before=source_before,
            )
        elif already_there:
            result.dst = already_there[0]
            result.skipped = True
    except Exception as e:
        result.error = f"multi-frame: {e}"
        if isinstance(e, DecodeResourceLimitError):
            result.error_code = e.error_code
        elif isinstance(e, OSError) and e.errno is not None:
            result.error_code = e.errno
    finally:
        _discard_temp_output(work_dir)
    result.elapsed = time.perf_counter() - t0
    if result.skipped:
        _journal_record_result(opts, result)
    elif result.error and not result.success:
        _journal_transition(
            opts, src, "failed", result=result, clear_temp=True,
            error=result.error, error_code=result.error_code,
        )
    return result


TAKEOUT_SUFFIX = ".supplemental-metadata"


def _takeout_base_name(src: Path) -> tuple[str, str]:
    """``a(2).jpg`` is the second ``a.jpg``: returns ("a.jpg", "2"), else (name, "")."""
    match = re.fullmatch(r"(.+)\((\d+)\)(\.[^.()]+)", src.name)
    return (match.group(1) + match.group(3), match.group(2)) if match else (src.name, "")


@functools.lru_cache(maxsize=32)
def _json_names_in(folder: str, changed_ns: int) -> frozenset[str]:
    """The .json files in a folder, read once per change to it."""
    try:
        with os.scandir(folder) as entries:
            return frozenset(entry.name for entry in entries if entry.name.lower().endswith(".json"))
    except OSError:
        return frozenset()


def _takeout_sidecars(src: Path) -> list[Path]:
    """Google Photos sidecars that may belong to ``src``, the likeliest first.

    Takeout names them ``a.jpg.supplemental-metadata.json``, cuts the suffix
    short when the name gets long (``a.jpg.supplemental-m.json``,
    ``a.jpg.suppl.json``), and puts a duplicate's number at the end:
    ``a(2).jpg`` goes with ``a.jpg.supplemental-metadata(2).json``. Older
    exports used ``a.jpg.json`` and ``a.json``.
    """
    base, copy = _takeout_base_name(src)
    number = f"({copy})" if copy else ""
    cuts = [TAKEOUT_SUFFIX[:end] for end in range(len(TAKEOUT_SUFFIX), 1, -1)] + [""]
    wanted = [f"{base}{cut}{number}.json" for cut in cuts]
    if copy:
        wanted += [f"{src.name}{cut}.json" for cut in cuts]
    wanted.append(f"{src.stem}.json")
    try:
        changed = src.parent.stat().st_mtime_ns
    except OSError:
        return []
    present = {name.lower(): name for name in _json_names_in(str(src.parent), changed)}
    found = dict.fromkeys(present[name.lower()] for name in wanted if name.lower() in present)
    return [src.parent / name for name in found]


def _ingest_adjacent_sidecars(
    src: Path, meta: dict, result: "ConvertResult",
) -> dict:
    """Detect and ingest adjacent .xmp and Google Photos .json sidecars into meta."""
    xmp_candidates = [
        src.with_suffix(src.suffix + ".xmp"),
        src.with_suffix(".xmp"),
    ]
    for xmp_path in xmp_candidates:
        if xmp_path.is_file() and "xmp" not in meta:
            try:
                xmp_data = xmp_path.read_bytes()
                if b"<x:xmpmeta" in xmp_data or b"xpacket" in xmp_data:
                    meta["xmp"] = xmp_data
                    result.warnings.append(f"sidecar-import: ingested {xmp_path.name}")
            except OSError as e:
                result.warnings.append(f"sidecar-import: failed to read {xmp_path.name} ({e})")
            break

    for gp_path in _takeout_sidecars(src):
        if gp_path.is_file():
            try:
                gp_data = json.loads(gp_path.read_text(encoding="utf-8"))
                title = gp_data.get("title") if isinstance(gp_data, dict) else None
                # Only a.json can belong to a.png as well as a.jpg. A sidecar named
                # after the whole file is that file's, and its title often differs:
                # Takeout shortens long names and replaces characters on disk.
                loose = gp_path.name.lower() == f"{src.stem}.json".lower()
                if loose and isinstance(title, str) and Path(title).suffix and title.lower() not in {
                    src.name.lower(), _takeout_base_name(src)[0].lower(),
                }:
                    result.warnings.append(
                        f"sidecar-import: {gp_path.name} describes {title}, so it wasn't used")
                    continue
                if isinstance(gp_data, dict) and ("photoTakenTime" in gp_data or "title" in gp_data):
                    meta["google_photos_sidecar"] = gp_data
                    result.warnings.append(f"sidecar-import: ingested Google Photos {gp_path.name}")

                    taken = gp_data.get("photoTakenTime")
                    if isinstance(taken, dict) and taken.get("timestamp"):
                        meta["_gp_timestamp"] = int(taken["timestamp"])
            except (OSError, TypeError, ValueError) as e:
                result.warnings.append(f"sidecar-import: failed to parse {gp_path.name} ({e})")
            break

    return meta


def _takeout_changes(
    src: Path, dst: Path, meta: dict, result: "ConvertResult", *, keep_location: bool,
) -> tuple[list[str], list[str]]:
    """ExifTool arguments for a Google Photos sidecar, and what to report about them."""
    from datetime import datetime, timedelta, timezone

    takeout = meta.get("google_photos_sidecar") or {}
    changes: list[str] = []
    notes: list[str] = []

    timestamp = meta.get("_gp_timestamp")
    if timestamp is not None:
        try:
            # Google stores UTC. The camera's own time is the local one people
            # expect, so it always stays.
            with _exiftool_source(src) as readable:
                found = json.loads(_run_exiftool(
                    ["-j", "-DateTimeOriginal", "-EXIF:CreateDate", readable,
                     os.path.abspath(dst)], timeout=15,
                ).stdout)
            # Counted from 1970: Windows can't turn an earlier timestamp into a date.
            taken = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=timestamp)
            date_str = f"{taken.year:04d}:{taken:%m:%d %H:%M:%S}"
            for tag, offset in (("DateTimeOriginal", "Original"), ("CreateDate", "Digitized")):
                # Cameras without a set clock write zeros or blanks.
                if not any(re.search("[1-9]", str(entry.get(tag, ""))) for entry in found):
                    changes += [
                        f"-ExifIFD:{tag}={date_str}", f"-ExifIFD:OffsetTime{offset}=+00:00",
                    ]
                    if tag == "DateTimeOriginal":
                        notes.append(
                            "sidecar-apply: set DateTimeOriginal from Google Photos timestamp (UTC)")
        except Exception as e:
            result.warnings.append(f"sidecar-apply: Google Photos timestamp failed ({e})")

    description = takeout.get("description")
    if isinstance(description, str) and description.strip():
        changes.append(f"-ImageDescription={description.strip()}")
        notes.append("sidecar-apply: set ImageDescription from Google Photos")

    location = takeout.get("geoData")
    if keep_location and isinstance(location, dict):
        try:
            lat, lon = float(location["latitude"]), float(location["longitude"])
        except (KeyError, TypeError, ValueError):
            lat = lon = 0.0
        if lat or lon:
            changes += [
                f"-GPSLatitude={abs(lat)}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                f"-GPSLongitude={abs(lon)}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
            ]
            notes.append("sidecar-apply: set GPS from Google Photos geoData")
    return changes, notes


def _write_companion(path: Path, write, result: "ConvertResult", done: str) -> None:
    """Create a file that belongs to an output, leaving any existing one alone."""
    taken = f"{path.name} already exists; left it as it is"
    if path.exists():
        result.warnings.append(taken)
        return
    temp = _new_temp_output(path.parent, path.suffix)
    try:
        write(temp)
        created = _publish_as(temp, path)
        result.warnings.append(done if created else taken)
        if created:
            result.written.append(path)
    finally:
        temp.unlink(missing_ok=True)


def _run_sidecar_hooks(
    src: Path, out_path: Path, meta: dict,
    result: "ConvertResult", emit_xmp_sidecar: bool, in_place: bool,
    stripping: bool = False, hdr_layer: bool = False,
):
    """Post-save sidecar generation: XMP, Live Photo .MOV, depth, HDR gain-map.

    ``stripping`` leaves out copies of files that still hold what the user
    asked to remove. ``hdr_layer`` says that the output lost its gain map.
    """
    if emit_xmp_sidecar and meta.get("xmp"):
        xmp_path = out_path.with_suffix(out_path.suffix + ".xmp")
        try:
            xmp_payload = meta["xmp"]
            if isinstance(xmp_payload, str):
                xmp_payload = xmp_payload.encode("utf-8")
            _write_companion(
                xmp_path, lambda path: path.write_bytes(xmp_payload), result,
                f"xmp-sidecar: wrote {xmp_path.name}",
            )
        except OSError as e:
            result.warnings.append(f"xmp-sidecar failed: {e}")

    if not in_place:
        mov_candidates = [
            src.with_suffix(".mov"), src.with_suffix(".MOV"),
            src.with_suffix(".heic.mov"),
        ]
        for mov in mov_candidates:
            if mov.exists():
                if stripping:
                    result.warnings.append(
                        f"live-photo: {mov.name} wasn't copied, because it still has its metadata"
                    )
                    break
                dst_mov = out_path.with_suffix(mov.suffix)
                try:
                    _write_companion(
                        dst_mov, lambda path: shutil.copy2(mov, path), result,
                        f"live-photo: copied {mov.name} -> {dst_mov.name}",
                    )
                except OSError as e:
                    result.warnings.append(f"live-photo: copy failed ({e})")
                break

    if src.suffix.lower() in HEIC_EXTS:
        depth_list = None
        try:
            heif_file = pillow_heif.read_heif(str(src))
            depth_list = getattr(heif_file, "depth_images", None)
        except Exception as e:
            depth_list = None
            result.warnings.append(f"depth: HEIC re-open failed ({e})")
        if depth_list:
            for i, depth in enumerate(depth_list):
                suffix = ".depth.png" if i == 0 else f".depth{i}.png"
                depth_path = out_path.with_suffix(suffix)
                try:
                    depth_img = Image.frombytes(
                        depth.mode, depth.size, bytes(depth.data),
                        "raw", depth.mode, depth.stride,
                    )
                    _write_companion(
                        depth_path, lambda path: depth_img.save(path, "PNG", optimize=True),
                        result,
                        f"depth: saved {depth_path.name} ({depth.size[0]}x{depth.size[1]})",
                    )
                except Exception as e:
                    result.warnings.append(f"depth: extract failed ({e})")

    archived = False
    if src.suffix.lower() in HEIC_EXTS and not in_place and not stripping:
        try:
            if hdr_layer or _exiftool_finds_hdr(src):
                hdr_layer = True
                gainmap_sidecar = out_path.with_suffix(".gainmap.heic")
                _write_companion(
                    gainmap_sidecar, lambda path: shutil.copy2(src, path), result,
                    f"hdr-gainmap: kept the original as {gainmap_sidecar.name}, "
                    "because the output has no HDR layer",
                )
                archived = True
        except Exception as e:
            result.warnings.append(f"hdr-gainmap: copy failed ({e})")
    if hdr_layer and not archived:
        result.warnings.append(
            "hdr-gainmap: the HDR layer was left out. The photo looks normal, "
            "but HDR screens won't brighten its highlights"
            + ("" if UHDR_READY else ". Install pyvips to keep it in JPEG output")
        )


def _exiftool_finds_hdr(src: Path) -> bool:
    if not HAS_EXIFTOOL:
        return False
    names = ("GainMapHeadroom", "HDRGainMap", "HDRImage", "HasHDR")
    probe = _run_exiftool(
        ["-j", *(f"-{name}" for name in names), os.path.abspath(src)], timeout=10,
    )
    if probe.returncode != 0 or not probe.stdout:
        return False
    found = json.loads(probe.stdout)
    return bool(found) and any(found[0].get(name) for name in names)


def _convert_file_vips(
    src: Path,
    output_dir: Path,
    fmt: str,
    jpeg_quality: int,
    preserve_structure: bool,
    base_dir: Path | None,
    in_place: bool,
    skip_existing: bool,
    prefix: str,
    suffix: str,
    policy: DecodeResourcePolicy | None = None,
    journal_opts: ConvertOptions | None = None,
    background: str = "white",
) -> ConvertResult:
    """Quality-only libvips fast path. Feature validation happens before use."""
    policy = _validate_decode_resource_policy(policy or DecodeResourcePolicy())
    t0 = time.perf_counter()
    try:
        size_before = src.stat().st_size
    except OSError:
        size_before = 0
    result = ConvertResult(
        src=src,
        size_before=size_before,
        format=str(fmt).lower(),
        backend="vips",
    )
    _journal_transition(journal_opts, src, "converting", result=result)
    temp_path: Path | None = None
    keep_reason = ""
    source_before = _file_fingerprint(src)
    try:
        fmt_key = str(fmt).lower()
        ext = VIPS_OUTPUT_EXTS.get(fmt_key)
        if not ext:
            raise RuntimeError(f"vips backend requires an explicit format, got {fmt}")
        if not _vips_format_available(fmt_key):
            raise RuntimeError(f"vips backend cannot save {fmt_key} with this libvips build")

        _probe_input_resource_policy(src, policy)
        vips_decode_started = time.perf_counter()

        if in_place:
            dest_dir = src.parent
        else:
            dest_dir = _structured_output_dir(src, output_dir, preserve_structure, base_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        stem = _file_stem(src, prefix, suffix)
        out_path = dest_dir / (stem + ext)

        same_output_as_source = in_place and _same_resolved_path(out_path, src)
        if skip_existing and out_path.exists() and not same_output_as_source:
            result.skipped = True
            result.dst = out_path
            result.size_after = out_path.stat().st_size
            result.elapsed = time.perf_counter() - t0
            _journal_transition(journal_opts, src, "skipped", output=out_path, result=result)
            return result

        left_out, cut_off = "", False
        try:
            with _open_picture(src) as img:
                left_out = _pictures_left_out(img, src)
                cut_off = _tiff_is_cut_off(img)
        except Exception:
            pass  # libvips reads a few types that Pillow can't
        if cut_off:
            raise RuntimeError("the image file is truncated")
        if left_out and in_place:
            keep_reason = left_out
        elif left_out:
            result.warnings.append(f"not everything was converted: {left_out}")

        temp_path = _new_temp_output(dest_dir, ext)
        _journal_transition(
            journal_opts, src, "prepared", output=out_path,
            temp=temp_path, result=result,
        )
        ok, msg = _vips_convert(src, temp_path, fmt_key, jpeg_quality, background)
        if not ok:
            raise RuntimeError(msg)
        if msg.startswith("depth:"):
            _warn(result, msg)
        _check_decode_resource_budget(
            (1, 1), "L", 1, policy, vips_decode_started,
        )
        if not temp_path.exists() or temp_path.stat().st_size == 0:
            raise RuntimeError(f"Output file missing or empty: {temp_path.name}")
        try:
            with _open_picture(temp_path) as verify_img:
                verify_img.load()
                result.dimensions_out = tuple(map(int, verify_img.size))
        except Exception as e:
            raise RuntimeError(f"Output validation failed: {e}")

        _journal_transition(
            journal_opts, src, "validated", output=out_path,
            temp=temp_path, result=result,
        )

        out_path = _commit_output(
            temp_path, out_path, src, result,
            in_place=in_place, keep_reason=keep_reason, source_before=source_before,
            before_publish=journal_opts.before_publish if journal_opts else None,
            keep_dates=journal_opts.keep_dates if journal_opts else True,
        )
        temp_path = None
        result.dst = out_path
        result.success = True
        result.size_after = out_path.stat().st_size
        result.metadata_report = {
            "before": {kind: False for kind in METADATA_KINDS},
            "after": {kind: False for kind in METADATA_KINDS},
            "dropped": [],
            "preserve_requested": False,
        }
        result.warnings.append("backend: vips quality-only conversion; metadata and advanced transforms not applied")
        result.elapsed = time.perf_counter() - t0
        _settle_source(
            journal_opts, src, result, [out_path],
            in_place=in_place, keep_reason=keep_reason, source_before=source_before,
        )
        return result
    except Exception as e:
        result.error = str(e)
        if isinstance(e, DecodeResourceLimitError):
            result.error_code = e.error_code
        elif isinstance(e, OSError) and e.errno is not None:
            import errno
            result.error_code = e.errno
        result.elapsed = time.perf_counter() - t0
        if result.success:
            _journal_record_result(journal_opts, result)
        else:
            _journal_transition(
                journal_opts, src, "failed", temp=temp_path,
                result=result, error=result.error, error_code=result.error_code,
            )
        return result
    finally:
        _discard_temp_output(temp_path)


def _add_tags(
    src: Path, path: Path, meta: dict, result: ConvertResult, strip_fields: frozenset[str],
    *, copy: bool, dpi: tuple[int, int] | None = None,
) -> bool:
    """Have ExifTool write what Pillow can't, and what a Google Photos sidecar says.

    Returns True if it wrote to ``path``.
    """
    changes, notes = [], []
    if meta.get("google_photos_sidecar"):
        changes, notes = _takeout_changes(
            src, path, meta, result, keep_location="gps" not in strip_fields)
    if not (copy or changes):
        return False
    written, message = _run_exiftool_copy(
        src, path, strip_fields, copy=copy, dpi=dpi, changes=changes)
    if not written and _exiftool_refused:
        notes = [f"metadata: copied without ExifTool, because {_exiftool_refused}"]
    elif not written:
        notes = [f"metadata: exiftool failed ({message}); Pillow fallback applied"]
    for note in notes:
        _warn(result, note)
    return written


def _jpeg_for_repacking(data: bytes, meta: dict, strip_fields: frozenset[str]) -> bytes:
    """The first picture of a JPEG file, with the metadata the output may carry."""
    data = _end_jpeg(data)
    if strip_fields:
        data = _strip_jpeg_segments(data, strip_fields)
    header = b"http://ns.adobe.com/xap/1.0/\0"
    xmp, position = meta.get("xmp", b""), 0
    parts = []
    for marker, start, end in _jpeg_segments(data):
        body = data[start + 4:end]
        if marker == 0xE2 and body.startswith(b"MPF\0"):
            continue  # the index of extra pictures, which don't come along
        if marker == 0xE2 and body.startswith(b"ICC_PROFILE\0") and not meta.get("icc_profile"):
            continue  # damaged, or made for other colors
        if marker == 0xE1 and body.startswith(header):
            if strip_fields or XMP_CONTAINER.search(body):
                continue
            xmp = b""  # stays as it is
        if marker == 0xE0 and not parts:
            position = 1
        parts.append(data[start:end])
    if xmp:
        if len(xmp) + len(header) > 65533:
            raise ValueError("its XMP data is too long")
        parts.insert(position, b"\xff\xe1" + struct.pack(">H", len(header) + len(xmp) + 2) + header + xmp)
    return b"\xff\xd8" + b"".join(parts)


def _jpeg_to_jxl(
    src: Path, dst: Path, meta: dict, strip_fields: frozenset[str], result: ConvertResult,
) -> bool:
    """Repack a JPEG as JPEG XL without decoding it, so every pixel stays the same.

    Metadata changes go into a copy of the JPEG first. The finished file can't be
    edited: decoders refuse it when its parts no longer add up to a JPEG.
    """
    jpeg_path = _new_temp_output(dst.parent, ".jpg")
    try:
        original = src.read_bytes()
        jpeg_path.write_bytes(_jpeg_for_repacking(original, meta, strip_fields))
        if HAS_EXIFTOOL and "all" not in strip_fields:
            _add_tags(src, jpeg_path, meta, result, strip_fields, copy=False)
        with _open_picture(jpeg_path) as image:
            image.save(dst, "JXL", lossless_jpeg=True, effort=7)
        if b"jbrd" not in dst.read_bytes():
            raise ValueError("the JPEG data is missing from the output")
        if jpeg_path.read_bytes() == original:
            _warn(result, "jxl: repacked without loss, so the original JPEG can be restored bit for bit")
        else:
            _warn(result, "jxl: repacked without loss, every pixel is the same")
        return True
    except Exception as e:
        _warn(result, f"jxl: this JPEG couldn't be repacked without loss ({e}), so it was re-encoded")
        return False
    finally:
        _discard_temp_output(jpeg_path)


def _jxl_to_jpeg(
    src: Path, dst: Path, meta: dict, strip_fields: frozenset[str], result: ConvertResult,
) -> bool:
    """Give back the JPEG that a repacked JPEG XL file was made from, without decoding it.

    pillow-jxl-plugin rebuilds those bytes when it opens the file, then decodes
    them, so converting back to JPEG would otherwise encode the picture again.
    """
    try:
        from pillow_jxl import Decoder

        rebuilt, _info, data, _icc, _boxes = Decoder(num_threads=-1)(src.read_bytes())
        if not rebuilt:
            return False
        original = bytes(data)
        dst.write_bytes(_jpeg_for_repacking(original, meta, strip_fields))
        if HAS_EXIFTOOL and "all" not in strip_fields:
            _add_tags(src, dst, meta, result, strip_fields, copy=False)
        if dst.read_bytes() == original:
            _warn(result, "jpeg: the original JPEG came back bit for bit from the JPEG XL file")
        else:
            _warn(result, "jpeg: the original JPEG's pixels came back from the JPEG XL file; only its metadata changed")
        return True
    except Exception as e:
        _warn(result, f"jpeg: the original JPEG couldn't be rebuilt ({e}), so it was re-encoded")
        return False


def convert_file(
    src: Path,
    output_dir: Path,
    seq: int = 1,
    *,
    opts: "ConvertOptions | None" = None,
    **kwargs,
) -> ConvertResult:
    """Convert a single image file. Thread-safe.

    Pass ``opts=ConvertOptions(...)`` for the canonical interface. Legacy
    keyword arguments (fmt, jpeg_quality, ...) are accepted for backward
    compatibility and auto-wrapped into a ConvertOptions — new code should
    use ``opts`` directly.
    """
    if opts is None:
        opts = ConvertOptions(**{
            k: v for k, v in kwargs.items()
            if k in ConvertOptions.__dataclass_fields__
        })
    fmt = opts.fmt
    jpeg_quality = opts.jpeg_quality
    preserve_metadata = opts.preserve_metadata
    preserve_structure = opts.preserve_structure
    base_dir = opts.base_dir
    in_place = opts.in_place
    skip_existing = opts.skip_existing
    resize_mode = opts.resize_mode
    prefix = opts.prefix
    suffix = opts.suffix
    lossless_webp = opts.lossless_webp
    progressive_jpeg = opts.progressive_jpeg
    chroma_subsampling = opts.chroma_subsampling
    convert_to_srgb = opts.convert_to_srgb
    tiff_compression = opts.tiff_compression
    png_compress_level = opts.png_compress_level
    use_exiftool = opts.use_exiftool
    name_template = opts.name_template
    only_if_smaller_pct = opts.only_if_smaller_pct
    dpi = opts.dpi
    icc_override = opts.icc_override
    emit_xmp_sidecar = opts.emit_xmp_sidecar
    recompress_lossless = opts.recompress_lossless
    quality_mode = opts.quality_mode
    watermark = opts.watermark
    canvas = opts.canvas
    avif_speed = opts.avif_speed
    avif_codec = opts.avif_codec
    png_lossy = opts.png_lossy
    backend = opts.backend
    strip_fields = opts.strip_fields or frozenset()
    if "all" in strip_fields:
        preserve_metadata = False
    if not preserve_metadata:
        strip_fields = frozenset({"all"})
    policy = _resource_policy_from_options(opts)
    _configure_heif_security_limit(policy.max_pixels)
    if src.suffix.lower() in PDF_EXTS and HAS_PDFIUM and backend != "vips":
        return _convert_animated_or_sequence(src, output_dir, fmt, True, opts=opts)
    if backend == "vips":
        return _convert_file_vips(
            background=opts.background,
            src=src,
            output_dir=output_dir,
            fmt=fmt,
            jpeg_quality=jpeg_quality,
            preserve_structure=preserve_structure,
            base_dir=base_dir,
            in_place=in_place,
            skip_existing=skip_existing,
            prefix=prefix,
            suffix=suffix,
            policy=policy,
            journal_opts=opts,
        )

    t0 = time.perf_counter()
    try:
        size_before = src.stat().st_size
    except OSError:
        size_before = 0
    result = ConvertResult(
        src=src,
        size_before=size_before,
        format=str(fmt).lower(),
        backend=str(backend).lower(),
    )
    _journal_transition(opts, src, "converting", result=result)
    img = None
    out_path = None
    temp_path = None
    keep_reason = ""
    source_before = _file_fingerprint(src)

    try:
        decode_started = time.perf_counter()
        try:
            img, meta = _open_image(src, policy)
        except TypeError as exc:
            # Keep compatibility with callers/tests that replace the legacy
            # one-argument opener while the built-in opener uses the policy.
            message = str(exc)
            if "positional argument" not in message and "given" not in message:
                raise
            img, meta = _open_image(src)
        _enforce_decode_resource_policy(
            img, policy, started_at=decode_started,
        )
        if note := img.info.pop("content_note", None):
            _warn(result, note)
        result.dimensions_in = tuple(map(int, img.size))
        left_out = _pictures_left_out(img, src)
        hdr_layer = _has_hdr_layer(img, src)
        gain_map_kept = False
        orientation = img.getexif().get(0x0112, 1) if hdr_layer else 1
        if hdr_layer and meta.get("xmp"):
            meta["xmp"] = _without_gain_map_xmp(meta["xmp"])

        if preserve_metadata:
            meta = _ingest_adjacent_sidecars(src, meta, result)

        result.metadata_report = {
            "before": _metadata_presence_from_image(img, meta, src),
            "after": {kind: False for kind in METADATA_KINDS},
            "dropped": [],
            "preserve_requested": bool(preserve_metadata),
        }

        # Warn when RAW files have no metadata to preserve
        if src.suffix.lower() in RAW_EXTS and not meta:
            result.warnings.append("RAW file: no EXIF/ICC metadata available after demosaic")

        # EXIF auto-rotate — apply orientation and strip the tag
        rotated = ImageOps.exif_transpose(img)
        if rotated is not None:
            img.close()
            img = rotated
        had_exif = "exif" in meta
        meta = _output_metadata(meta, opts, result, groups=strip_fields)
        # A block that couldn't be cleaned mustn't come back through ExifTool.
        copy_tags = use_exiftool and ("exif" in meta or not had_exif)
        # Rotation doesn't count as a change: a lossless copy keeps the original
        # pixels and their orientation tag.
        old_img = img
        img, pixels_changed, see_through = _transform_image(img, meta, opts, result, src)
        if old_img is not img:
            old_img.close()

        # Determine output format
        plugin_encoder = None
        fmt_key = str(fmt).lower()
        if fmt_key in PLUGIN_ENCODERS:
            plugin_encoder = PLUGIN_ENCODERS[fmt_key]
            out_fmt = fmt_key
        elif fmt == "auto":
            if see_through:
                out_fmt = "PNG"
            else:
                out_fmt = "JPEG"
                if jpeg_quality == 92 and not _is_photographic(img):
                    jpeg_quality = 85
                    result.warnings.append("auto: graphic content detected, quality reduced to 85")
        elif fmt == "jpeg":
            out_fmt = "JPEG"
        elif fmt == "png":
            out_fmt = "PNG"
        elif fmt == "webp":
            out_fmt = "WEBP"
        elif fmt == "tiff":
            out_fmt = "TIFF"
        elif fmt == "avif":
            if not HAS_AVIF:
                raise RuntimeError(
                    "AVIF output requires Pillow >=11.3 with native AVIF support "
                    "(pillow-heif >=1.0 deprecated its AVIF encoder)."
                )
            out_fmt = "AVIF"
        elif fmt == "jxl":
            if not HAS_JXL:
                raise RuntimeError("JPEG XL output requires pillow-jxl-plugin (pip install pillow-jxl-plugin)")
            out_fmt = "JXL"
        elif fmt == "htj2k":
            if _htj2k_codec() is None:
                raise RuntimeError(HTJ2K_MISSING)
            out_fmt = "HTJ2K"
        else:
            raise RuntimeError(f"Unsupported output format: {fmt}")
        result.format = str(out_fmt).lower()

        # Same-format guard — skip if input is already the output format
        # and no processing (resize, sRGB, strip metadata) is requested
        src_ext = src.suffix.lower()
        same_fmt = (
            (out_fmt == "JPEG" and src_ext in JPEG_EXTS)
            or (out_fmt == "PNG" and src_ext in PNG_EXTS)
            or (out_fmt == "WEBP" and src_ext in WEBP_EXTS)
            or (out_fmt == "AVIF" and src_ext in AVIF_EXTS)
            or (out_fmt == "TIFF" and src_ext in TIFF_EXTS)
            or (out_fmt == "JXL" and src_ext in JXL_EXTS)
            or (plugin_encoder is not None and src_ext == getattr(plugin_encoder, "extension", ""))
        )
        no_processing = (
            resize_mode == "none"
            and not convert_to_srgb
            and not strip_fields
            and not watermark
            and canvas is None
            and not pixels_changed
            and dpi is None
            and icc_override is None
            and not name_template
            and only_if_smaller_pct is None
            and quality_mode is None
            and not _has_edits(opts)
            and not (png_lossy and out_fmt == "PNG")
        )
        if same_fmt and no_processing and not recompress_lossless:
            result.skipped = True
            result.warnings.append(f"Skipped: already {out_fmt} and no processing requested")
            result.elapsed = time.perf_counter() - t0
            _journal_transition(opts, src, "skipped", result=result)
            return result

        ext_map = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "AVIF": ".avif", "TIFF": ".tiff", "JXL": ".jxl",
                   "HTJ2K": ".j2c"}
        ext = getattr(plugin_encoder, "extension", None) if plugin_encoder is not None else ext_map.get(out_fmt, ".jpg")

        # Build output path — in-place writes next to the source file
        if in_place:
            dest_dir = src.parent
        else:
            dest_dir = _structured_output_dir(src, output_dir, preserve_structure, base_dir)

        # Output filename — template language wins; prefix/suffix is the
        # backward-compat path when name_template is None.
        if name_template:
            out_path, notes = _path_from_template(
                opts, src, dest_dir, img.size, result.format, ext, seq)
            result.warnings.extend(notes)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            stem = out_path.stem
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            stem = _file_stem(src, prefix, suffix)
            out_path = dest_dir / (stem + ext)

        # Skip if output already exists
        same_output_as_source = in_place and _same_resolved_path(out_path, src)
        if skip_existing and out_path.exists() and not same_output_as_source:
            result.skipped = True
            result.dst = out_path
            result.size_after = out_path.stat().st_size
            result.elapsed = time.perf_counter() - t0
            _journal_transition(opts, src, "skipped", output=out_path, result=result)
            return result

        temp_path = _new_temp_output(out_path.parent, ext)
        _journal_transition(
            opts, src, "prepared", output=out_path, temp=temp_path, result=result,
        )

        # Lossless recompress: JPEG to JPEG with the same pixels, through
        # jpegoptim or jpegtran. Only possible while nothing changed the image.
        encoded = repacked = False
        expected_size = img.size
        if (out_fmt == "JXL" and img.mode in ("L", "RGB") and src_ext in JPEG_EXTS
                and not (pixels_changed or icc_override or quality_mode)):
            encoded = repacked = _jpeg_to_jxl(src, temp_path, meta, strip_fields, result)
            if repacked:
                expected_size = result.dimensions_in
        if out_fmt == "JPEG" and src_ext in JXL_EXTS and _jxl_holds_jpeg(src):
            if pixels_changed or dpi or icc_override or quality_mode:
                _warn(result, "jpeg: re-encoded, because other settings change the image; "
                              "without them the original JPEG would come back bit for bit")
            else:
                encoded = _jxl_to_jpeg(src, temp_path, meta, strip_fields, result)
                if encoded:
                    expected_size = result.dimensions_in
        if recompress_lossless and out_fmt == "JPEG" and src_ext in JPEG_EXTS:
            if pixels_changed or dpi or icc_override or quality_mode:
                result.warnings.append(
                    "recompress: not used, because other settings change the image"
                )
            else:
                encoded, tool = _recompress_jpeg_lossless(
                    src, temp_path, not preserve_metadata, strip_fields,
                )
                if (encoded and same_output_as_source and preserve_metadata and not strip_fields
                        and not meta.get("google_photos_sidecar")
                        and temp_path.stat().st_size >= result.size_before):
                    _discard_temp_output(temp_path)
                    temp_path = None
                    result.skipped = True
                    result.warnings.append("recompress: already as small as it gets")
                    result.elapsed = time.perf_counter() - t0
                    _journal_transition(
                        opts, src, "skipped", result=result,
                        source_delete="retained", clear_temp=True,
                    )
                    return result
                if encoded:
                    expected_size = result.dimensions_in
                    if preserve_metadata and not strip_fields:
                        left_out = ""  # everything behind the picture was copied too
                    result.warnings.append(f"recompress: pixel-lossless via {tool}")
                elif in_place:
                    # The original would be gone, so never settle for a lossy copy.
                    _discard_temp_output(temp_path)
                    temp_path = None
                    result.skipped = True
                    _keep_source(result, f"lossless recompress didn't run ({tool})")
                    result.elapsed = time.perf_counter() - t0
                    _journal_transition(
                        opts, src, "skipped", result=result,
                        source_delete="retained", clear_temp=True,
                    )
                    return result
                else:
                    result.warnings.append(
                        f"recompress: {tool}; falling back to standard re-encode"
                    )
        if left_out and in_place:
            keep_reason = left_out
        elif left_out:
            result.warnings.append(f"not everything was converted: {left_out}")

        if not encoded:
            old_img = img
            img = _fit_for_format(img, meta, out_fmt, result, opts.background)
            if not preserve_metadata:
                img = _drop_profile(img, meta, result)
            if old_img is not img:
                old_img.close()
            save_kwargs = _metadata_save_args(out_fmt, meta)
            _png_text_left_out(meta, out_fmt, result)

            # Format-specific options
            if out_fmt == "JPEG":
                save_kwargs["quality"] = jpeg_quality
                save_kwargs["subsampling"] = 2 if chroma_subsampling else 0
                save_kwargs["optimize"] = True
                if progressive_jpeg:
                    save_kwargs["progressive"] = True
                if opts.jpegli:
                    if _jpegli_encoder():
                        save_kwargs["jpegli"] = True
                    else:
                        _warn(result, "jpegli: imagecodecs isn't installed, so Pillow wrote this JPEG "
                                      "(pip install imagecodecs)")
            elif out_fmt == "PNG":
                save_kwargs["optimize"] = True
                save_kwargs["compress_level"] = png_compress_level
            elif out_fmt == "HTJ2K":
                save_kwargs = {"quality": jpeg_quality}
                if preserve_metadata and (meta.get("exif") or meta.get("xmp")):
                    _warn(result, "htj2k: an HTJ2K codestream has no room for EXIF or XMP, so they were left out")
            elif out_fmt == "WEBP":
                if lossless_webp:
                    save_kwargs["lossless"] = True
                else:
                    save_kwargs["quality"] = jpeg_quality
                save_kwargs["method"] = 4
            elif out_fmt == "TIFF":
                if tiff_compression == "lzw":
                    save_kwargs["compression"] = "tiff_lzw"
                elif tiff_compression == "deflate":
                    save_kwargs["compression"] = "tiff_deflate"
                if _requires_bigtiff(img):
                    save_kwargs["big_tiff"] = True
                    result.warnings.append("tiff: using BigTIFF for >4 GB estimated output")
            elif out_fmt == "AVIF":
                save_kwargs["quality"] = jpeg_quality
                save_kwargs["speed"] = avif_speed
                codec, note = _usable_avif_codec(avif_codec)
                if codec:
                    save_kwargs["codec"] = codec
                if note:
                    _warn(result, note)
            elif out_fmt == "JXL":
                save_kwargs.update(
                    {"quality": jpeg_quality} if quality_mode else _jxl_quality(jpeg_quality),
                    effort=7)

            # Optional DPI tag — JPEG/TIFF/PNG support dpi; ignore for others.
            if dpi and out_fmt in ("JPEG", "PNG", "TIFF"):
                save_kwargs["dpi"] = dpi

            # From here on the encoders only see what save_kwargs hands them.
            _forget_image_info(img)

            # --quality-mode binary search: tune the quality kwarg to hit a size
            # or PSNR target. Only meaningful for lossy formats with a quality knob.
            if quality_mode and out_fmt in ("JPEG", "WEBP", "AVIF", "JXL"):
                mode_name, target_val = quality_mode
                search = {}
                best_q, best_sz, best_metric = _binary_search_quality(
                    img, out_fmt, target_val, mode_name, save_kwargs, stats=search,
                )
                chroma_note = ""
                if out_fmt == "JPEG" and not chroma_subsampling:
                    at_420 = _search_at_420(
                        img, target_val, mode_name, save_kwargs,
                        (best_q, best_sz, best_metric), search)
                    if at_420:
                        best_q, best_sz, best_metric = at_420
                        save_kwargs["subsampling"] = 2
                        chroma_note = ", chroma 4:2:0"
                    elif search.get("tried_420"):
                        chroma_note = ", chroma 4:4:4 (4:2:0 was no better)"
                save_kwargs["quality"] = best_q
                target_met = True
                if mode_name == "target-kb" and best_sz > 0:
                    if best_sz / 1024.0 > target_val:
                        target_met = False
                elif mode_name in ("target-psnr", "target-ssimulacra2"):
                    if best_metric < target_val:
                        target_met = False
                msg = (
                    f"quality-mode {mode_name}: q={best_q}, "
                    f"size={best_sz}B, metric={best_metric:.2f}, "
                    f"tries={search.get('tries', 0)}{chroma_note}"
                )
                if not target_met:
                    msg += f" (target {target_val} not achieved at q={best_q})"
                result.warnings.append(msg)
            plugin_save_options = None
            if plugin_encoder is not None:
                plugin_save_options = dict(save_kwargs)
                plugin_save_options.setdefault("quality", jpeg_quality)
                plugin_save_options.update({
                    "fmt": out_fmt,
                    "extension": ext,
                    "preserve_metadata": preserve_metadata,
                    "source": str(src),
                })

            if plugin_encoder is not None:
                plugin_encoder.save(img, temp_path, dict(plugin_save_options or {}))
                result.warnings.append(f"plugin encoder: {out_fmt}")
            elif hdr_layer and UHDR_READY and out_fmt == "JPEG" and canvas is None and not opts.border_width:
                # Turns, resizes and color edits leave the gain map lined up.
                why = _save_jpeg_with_gain_map(img, temp_path, save_kwargs, src, orientation)
                gain_map_kept = not why
                if why:
                    result.warnings.append(f"hdr-gainmap: couldn't keep the HDR layer ({why})")
                    _save_image(img, temp_path, out_fmt, save_kwargs, result)
            else:
                _save_image(img, temp_path, out_fmt, save_kwargs, result)

            # pngquant lossy optimization — 50-80% size reduction via quantization.
            if png_lossy and out_fmt == "PNG" and PNGQUANT_PATH:
                try:
                    proc = _run_tool(
                        [PNGQUANT_PATH, "--force", "--output", temp_path.name,
                         "--quality=65-80", "--skip-if-larger", temp_path.name],
                        timeout=60, cwd=temp_path.parent,
                    )
                    if proc.returncode == 0:
                        result.warnings.append("png: pngquant lossy optimization applied")
                    elif proc.returncode == 99:
                        result.warnings.append("png: pngquant skipped (output not smaller)")
                except Exception as e:
                    result.warnings.append(f"pngquant failed: {e}")

        # ExifTool pass: maker notes, IPTC and whatever else Pillow can't carry,
        # plus values from a Google Photos sidecar. One run for all of it.
        tagged = False
        if HAS_EXIFTOOL and preserve_metadata and not repacked and out_fmt != "HTJ2K":
            tagged = _add_tags(
                src, temp_path, meta, result, strip_fields,
                copy=copy_tags and not encoded, dpi=dpi)

        # Decode the finished file completely, after everything that writes to it.
        if plugin_encoder is not None:
            if not temp_path.exists() or temp_path.stat().st_size == 0:
                raise RuntimeError(f"Output file missing or empty: {temp_path.name}")
            try:
                result.dimensions_out = _verify_output(temp_path, expected_size)
            except RuntimeError:
                # A plugin's own format may be one that only the plugin can read.
                result.warnings.append("plugin output: couldn't be opened to check it")
                keep_reason = keep_reason or "the plugin's output couldn't be checked"
        else:
            try:
                result.dimensions_out = _verify_output(temp_path, expected_size)
            except RuntimeError:
                if not (tagged and _undo_exiftool(temp_path)):
                    raise
                result.dimensions_out = _verify_output(temp_path, expected_size)
                result.warnings.append(
                    "metadata: ExifTool damaged the file, so its changes were undone"
                )

        _journal_transition(
            opts, src, "validated", output=out_path,
            temp=temp_path, result=result,
        )

        # Cross-decoder check via ffprobe when available — second opinion that
        # the file is parseable by something other than libpillow / libheif.
        # Free run for formats ffprobe natively supports (jpeg, png, webp,
        # avif, tiff). Failures don't fail the convert — just log a WARN.
        if FFPROBE_PATH and out_fmt in ("JPEG", "PNG", "WEBP", "AVIF", "TIFF"):
            try:
                pr = _run_tool(
                    [FFPROBE_PATH, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "stream=width,height", "-of", "csv=p=0",
                     temp_path],
                    timeout=10,
                )
                if pr.returncode == 0 and pr.stdout.strip():
                    dims = pr.stdout.strip().split(",")
                    if len(dims) >= 2:
                        ffw, ffh = int(dims[0]), int(dims[1])
                        if (ffw, ffh) != expected_size:
                            result.warnings.append(
                                f"validator: ffprobe disagrees on dims "
                                f"({ffw}x{ffh} vs Pillow {expected_size})"
                            )
            except Exception:
                pass

        # only-if-smaller: decided before the output gets its real name.
        pending_size = temp_path.stat().st_size
        if only_if_smaller_pct is not None and only_if_smaller_pct > 0:
            threshold_ratio = (100.0 - only_if_smaller_pct) / 100.0
            if result.size_before > 0 and pending_size > 0 and (pending_size / result.size_before) > threshold_ratio:
                _discard_temp_output(temp_path)
                temp_path = None
                result.dst = None
                result.success = False
                result.skipped = True
                result.size_after = pending_size
                result.warnings.append(
                    f"only-if-smaller: output {pending_size}B was "
                    f">{threshold_ratio*100:.0f}% of source {result.size_before}B; "
                    f"discarded, keeping original"
                )
                result.elapsed = time.perf_counter() - t0
                _journal_transition(opts, src, "deferred", result=result)
                return result

        _finalize_metadata_report(
            result,
            _metadata_presence_from_path(temp_path),
            preserve_metadata,
            src=src,
        )

        # Windows won't move a file that's still open.
        img.close()
        out_path = _commit_output(
            temp_path, out_path, src, result,
            in_place=in_place, keep_reason=keep_reason, source_before=source_before,
            before_publish=opts.before_publish if opts else None,
            keep_dates=opts.keep_dates if opts else True,
        )
        _discard_temp_output(temp_path)
        temp_path = None
        result.dst = out_path
        result.size_after = pending_size
        result.success = True

        # Optional quality verification — butteraugli / ffmpeg-quality-metrics.
        # Cheap shell-out; only runs when caller asked for it.
        # Note: convert_file doesn't currently expose verify_quality directly,
        # so the GUI/CLI pass it via the result.warnings post-write
        # block; see post-loop verify in _run_cli.

        _run_sidecar_hooks(
            src, out_path, meta, result, emit_xmp_sidecar, in_place,
            stripping=bool(strip_fields),
            hdr_layer=hdr_layer and not gain_map_kept and not (
                encoded and not repacked and preserve_metadata and not strip_fields),
        )

        result.elapsed = time.perf_counter() - t0
        _settle_source(
            opts, src, result, [out_path],
            in_place=in_place, keep_reason=keep_reason, source_before=source_before,
        )

    except Exception as e:
        result.error = str(e)
        if isinstance(e, DecodeResourceLimitError):
            result.error = f"resource-limit: {e}"
            result.error_code = e.error_code
        elif isinstance(e, OSError) and e.errno is not None:
            import errno
            result.error_code = e.errno
        result.elapsed = time.perf_counter() - t0
        if result.success:
            if in_place and not (result.src_replaced or result.src_kept_reason):
                _keep_source(result, f"a later step failed: {e}")
            _journal_record_result(opts, result)
        else:
            _journal_transition(
                opts, src, "failed", output=out_path, temp=temp_path,
                result=result, error=result.error, error_code=result.error_code,
            )
        # Nothing has a real name until it's finished, so only temp files go.
        _discard_temp_output(temp_path)
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass

    result.elapsed = time.perf_counter() - t0
    return result


# ── Worker Threads ───────────────────────────────────────────────────────────


class _ThumbnailLoader(QThread):
    """Make small previews off the GUI thread.

    The window asks only for the rows on screen (``want``), so a long list
    never decodes thousands of images nobody looks at.
    """
    thumbnail_ready = pyqtSignal(str, object)  # source path, QImage

    def __init__(self, files=(), size: int = 48, *, wait_for_more: bool = False):
        super().__init__()
        self._files = list(files)
        self._size = size
        self._stop = False
        self._wait_for_more = wait_for_more
        self._wake = threading.Condition()
        self._done: set[str] = set()

    def stop(self):
        with self._wake:
            self._stop = True
            self._wake.notify_all()

    def want(self, files):
        """Load these next; rows asked for earlier and scrolled away are dropped."""
        with self._wake:
            self._files = [f for f in files if str(f) not in self._done]
            self._wake.notify_all()

    def _next_file(self):
        with self._wake:
            while not self._files and self._wait_for_more and not self._stop:
                self._wake.wait()
            if self._stop or not self._files:
                return None
            path = self._files.pop(0)
            self._done.add(str(path))
            return path

    def run(self):
        sz = self._size
        while (path := self._next_file()) is not None:
            try:
                drawn = path.suffix.lower() in SVG_EXTS | PDF_EXTS  # Pillow can't read these
                with (_open_image(path)[0] if drawn else _open_picture(path)) as img:
                    _enforce_decode_resource_policy(
                        img, DecodeResourcePolicy(), load=True,
                    )
                    img = img.copy() if drawn else img
                    img.thumbnail((sz, sz), Image.Resampling.LANCZOS)
                    self.thumbnail_ready.emit(str(path), _qimage_from_picture(img))
            except Exception:
                pass


def _qimage_from_picture(img: Image.Image):
    """Copy a decoded picture into a QImage with an explicit row stride."""
    from PyQt6.QtGui import QImage
    rgb = img if img.mode == "RGBA" else _reduce_depth(img).convert("RGB")
    if rgb.mode == "RGBA":
        data = rgb.tobytes("raw", "RGBA")
        return QImage(data, rgb.width, rgb.height, rgb.width * 4, QImage.Format.Format_RGBA8888).copy()
    data = rgb.tobytes("raw", "RGB")
    return QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888).copy()


class _PreviewEncodeWorker(QThread):
    """Encode one file with the batch settings, for the compare view."""
    encoded = pyqtSignal(int, object, object, object, str)  # request, result, after, before, error

    def __init__(self, request: int, src: Path, opts: "ConvertOptions", out_dir: Path, load_source: bool):
        super().__init__()
        self._request = request
        self._src = src
        self._opts = opts
        self._out_dir = out_dir
        self._load_source = load_source

    def run(self):
        before = after = None
        try:
            if self._load_source:
                img, _meta = _open_image(self._src)
                with img:
                    before = _qimage_from_picture(ImageOps.exif_transpose(img))
            result = convert_file(self._src, self._out_dir, opts=self._opts)
            if result.success and not result.skipped and result.dst:
                img, _meta = _open_image(result.dst)
                with img:
                    after = _qimage_from_picture(img)
        except Exception as exc:  # shown in the dialog, never swallowed
            self.encoded.emit(self._request, None, None, before, str(exc))
            return
        self.encoded.emit(self._request, result, after, before, "")


class _CompareView(QWidget):
    """The original left of the divider and the output right of it, under one zoom and pan."""

    HANDLE = 10  # pixels either side of the divider that grab it

    def __init__(self, parent=None):
        super().__init__(parent)
        self.before: QPixmap | None = None
        self.after: QPixmap | None = None
        self.divider = 0.5        # share of the width left of the divider
        self.zoom = 1.0           # 1.0 fits the whole picture
        self.pan = QPointF(0, 0)  # picture offset in widget pixels
        self._drag: str | None = None
        self._last = QPointF(0, 0)
        self.setMinimumSize(320, 240)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Before and after comparison")
        self.setAccessibleDescription("Original left of the divider, converted output right of it")

    def image_rect(self) -> QRectF:
        if self.before is None or self.before.isNull():
            return QRectF()
        width, height = self.before.width(), self.before.height()
        scale = min(self.width() / width, self.height() / height) * self.zoom
        return QRectF(
            (self.width() - width * scale) / 2 + self.pan.x(),
            (self.height() - height * scale) / 2 + self.pan.y(),
            width * scale, height * scale,
        )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(CAT["crust"]))
        if self.before is None:
            painter.setPen(QColor(CAT["subtext0"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.tr("Loading..."))
            return
        target = self.image_rect()
        split = self.width() * self.divider
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.zoom < 4)
        for pixmap, clip in (
            (self.before, QRectF(0, 0, split, self.height())),
            (self.after, QRectF(split, 0, self.width() - split, self.height())),
        ):
            if pixmap is None:
                continue
            painter.save()
            painter.setClipRect(clip)
            painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
            painter.restore()
        pen = QPen(QColor(CAT["text"]))
        pen.setWidth(2)
        painter.setPen(pen)
        painter.drawLine(QPointF(split, 0), QPointF(split, self.height()))
        painter.setBrush(QColor(CAT["blue"]))
        painter.drawEllipse(QPointF(split, self.height() / 2), 7, 7)

    def _near_divider(self, x: float) -> bool:
        return abs(x - self.width() * self.divider) <= self.HANDLE

    def mousePressEvent(self, event):
        position = event.position()
        self._drag = "divider" if self._near_divider(position.x()) else "pan"
        self._last = position

    def mouseMoveEvent(self, event):
        position = event.position()
        if self._drag == "divider":
            self.divider = min(1.0, max(0.0, position.x() / max(1, self.width())))
        elif self._drag == "pan":
            self.pan += position - self._last
            self._last = position
        else:
            self.setCursor(
                Qt.CursorShape.SplitHCursor if self._near_divider(position.x())
                else Qt.CursorShape.OpenHandCursor
            )
            return
        self.update()

    def mouseReleaseEvent(self, event):
        self._drag = None

    def wheelEvent(self, event):
        steps = event.angleDelta().y() / 120
        old = self.image_rect()
        if not steps or old.isNull():
            return
        self.zoom = min(32.0, max(1.0, self.zoom * 1.25 ** steps))
        if self.zoom == 1.0:
            self.pan = QPointF(0, 0)
        else:  # keep the point under the pointer where it is
            position = event.position()
            fx = (position.x() - old.x()) / old.width()
            fy = (position.y() - old.y()) / old.height()
            new = self.image_rect()
            self.pan += QPointF(
                position.x() - (new.x() + fx * new.width()),
                position.y() - (new.y() + fy * new.height()),
            )
        self.update()

    def keyPressEvent(self, event):
        step = {Qt.Key.Key_Left: -0.05, Qt.Key.Key_Right: 0.05}.get(event.key())
        if step is None:
            super().keyPressEvent(event)
            return
        self.divider = min(1.0, max(0.0, self.divider + step))
        self.update()


class CompareDialog(QDialog):
    """Show one file before and after conversion, re-encoding as quality changes."""

    def __init__(self, src: Path, options_for: Callable[[int], "ConvertOptions"], quality: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Compare: {}").format(src.name))
        self._src = src
        self._options_for = options_for
        self._scratch = tempfile.TemporaryDirectory(prefix="imgconverter-compare-")
        self._request = 0
        self._workers: list[_PreviewEncodeWorker] = []
        self.last_result: ConvertResult | None = None

        self.view = _CompareView(self)
        self.before_label = QLabel(self.tr("Before: {}").format(_fmt_size(_size_or_zero(src))))
        self.after_label = QLabel(self.tr("After: encoding..."))
        self.after_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.quality_slider.setRange(1, 100)
        self.quality_slider.setValue(quality)
        self.quality_slider.setAccessibleName(self.tr("Preview quality"))
        self.quality_value = QLabel(str(quality))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._encode)
        self.quality_slider.valueChanged.connect(lambda value: (self.quality_value.setText(str(value)), self._timer.start()))

        sizes = QHBoxLayout()
        sizes.addWidget(self.before_label)
        sizes.addStretch(1)
        sizes.addWidget(self.after_label)
        controls = QHBoxLayout()
        controls.addWidget(QLabel(self.tr("Quality")))
        controls.addWidget(self.quality_slider, 1)
        controls.addWidget(self.quality_value)
        hint = QLabel(self.tr("Drag the divider to compare. Scroll to zoom both sides, drag to pan."))
        hint.setObjectName("hintLabel")
        layout = QVBoxLayout(self)
        layout.addLayout(sizes)
        layout.addWidget(self.view, 1)
        layout.addLayout(controls)
        layout.addWidget(hint)
        self.resize(960, 680)
        self._encode()

    def _encode(self):
        self._request += 1
        out_dir = Path(tempfile.mkdtemp(dir=self._scratch.name))
        worker = _PreviewEncodeWorker(
            self._request, self._src, self._options_for(self.quality_slider.value()),
            out_dir, load_source=self.view.before is None and self._request == 1,
        )
        worker.encoded.connect(self._on_encoded)
        self._workers = [w for w in self._workers if w.isRunning()] + [worker]
        self.after_label.setText(self.tr("After: encoding..."))
        worker.start()

    def _on_encoded(self, request: int, result, after, before, error: str):
        if before is not None:
            self.view.before = QPixmap.fromImage(before)
        if request != self._request:
            self.view.update()
            return  # a newer quality is on its way
        self.last_result = result
        if error or result is None:
            self.after_label.setText(self.tr("After: couldn't encode ({})").format(error))
        elif result.skipped:
            self.view.after = None
            self.after_label.setText(self.tr("After: a batch would skip this file ({})").format(result.error or "; ".join(result.warnings)))
        elif not result.success:
            self.view.after = None
            self.after_label.setText(self.tr("After: failed ({})").format(result.error))
        else:
            self.view.after = QPixmap.fromImage(after) if after is not None else None
            share = result.size_after / result.size_before * 100 if result.size_before else 0
            self.after_label.setText(self.tr("After ({}): {}, {}% of the original").format(
                (result.format or result.dst.suffix.lstrip(".")).upper(), _fmt_size(result.size_after), f"{share:.0f}",
            ))
        self.view.update()

    def done(self, code):
        self._timer.stop()
        for worker in self._workers:
            worker.wait()  # a deleted running thread ends the app
        self._workers = []
        self._scratch.cleanup()
        super().done(code)


class _SortKeyItem(QTableWidgetItem):
    """A table cell that sorts by the number it holds, not by its text."""

    def __lt__(self, other):
        mine = self.data(Qt.ItemDataRole.UserRole)
        theirs = other.data(Qt.ItemDataRole.UserRole)
        if isinstance(mine, (int, float)) and isinstance(theirs, (int, float)):
            return mine < theirs
        return super().__lt__(other)


REVIEW_FILL_CHUNK = 400  # rows added per pass of the event loop


class _RunNowWorker(QThread):
    scan_ready = pyqtSignal(int)
    progress = pyqtSignal(int, int)
    finished_run = pyqtSignal(int, int, int, str)  # ok, fail, skipped, error/cancelled

    def __init__(self, source_dir: Path, output_dir: Path, opts: "ConvertOptions", parent=None):
        super().__init__(parent)
        self._source_dir = Path(source_dir)
        self._output_dir = output_dir
        self._opts = opts
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        ok = fail = skipped = 0
        try:
            scan = scan_directory(
                self._source_dir,
                recursive=True,
                exclude_roots=(
                    [self._output_dir]
                    if _path_is_within(self._output_dir, self._source_dir)
                    else []
                ),
            )
        except Exception as exc:
            self.finished_run.emit(0, 0, 0, str(exc))
            return
        files = list(scan.files)
        opts = self._opts
        records = None
        if opts.in_place:
            records = _WatchRecords(self._source_dir, self._source_dir, in_place=True)
            if records.lost:
                records.close()
                self.finished_run.emit(0, 0, 0, self.tr(
                    "The record of photos already converted in this folder was damaged, so nothing "
                    "was converted. Run it again to convert every photo in the folder."
                ))
                return
            opts = replace(opts, before_publish=records.expect)
            files = [f for f in files if not records.state(f, _file_fingerprint(f))]
        self.scan_ready.emit(len(files))
        for seq_i, f in enumerate(files, start=1):
            if self._stop:
                break
            before = _file_fingerprint(f)
            r = convert_file(f, self._output_dir, seq=seq_i, opts=opts)
            if records is not None and (r.success or r.skipped):
                try:
                    records.remember(f, before, r)
                except OSError as exc:
                    _diag_log(f"watch record not saved: {exc}", level="WARNING")
            if r.success:
                ok += 1
            elif r.skipped:
                skipped += 1
            else:
                fail += 1
            self.progress.emit(seq_i, len(files))
        if records is not None:
            records.close()
        self.finished_run.emit(ok, fail, skipped, "cancelled" if self._stop else "")


def _set_process_priority_low():
    try:
        if sys.platform == "win32":
            import ctypes
            BELOW_NORMAL = 0x00004000
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(), BELOW_NORMAL)
        else:
            os.nice(10)
    except OSError:
        pass


def _restore_process_priority():
    try:
        if sys.platform == "win32":
            import ctypes
            NORMAL = 0x00000020
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(), NORMAL)
    except OSError:
        pass


class ConvertWorker(QThread):
    verify_quality = False  # check each output with butteraugli or ffmpeg-quality-metrics
    progress = pyqtSignal(int, int)       # current, total
    current_file = pyqtSignal(str)        # filename currently processing
    file_done = pyqtSignal(object)        # ConvertResult
    finished_all = pyqtSignal(list)        # list[ConvertResult]
    log = pyqtSignal(str)

    def __init__(self, files: list[Path], output_dir: Path,
                 opts: ConvertOptions, workers: int = 4,
                 frames: str = "first", resume_from: Path | None = None):
        super().__init__()
        self.files = list(files)
        self.resume_from = resume_from  # the journal of a batch that stopped halfway
        self.output_dir = Path(output_dir)
        self.opts = opts
        self.workers = workers
        self.frames = frames
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

    def stop(self):
        self._stop_event.set()
        self._pause_event.set()

    def pause(self):
        self._pause_event.clear()

    def resume(self):
        self._pause_event.set()

    @property
    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def run(self):
        results: list[ConvertResult] = []
        try:
            if self._open_journal():
                self._convert_all(results)
        finally:
            self._close_journal()
        self.finished_all.emit(results)

    def _open_journal(self) -> bool:
        """Note how far each file gets, so a crash or Stop leaves something to resume."""
        if self.resume_from:
            journal = _open_batch_journal(self.resume_from)
            if journal is None:
                self.log.emit("[ERROR] That batch can't be resumed. Another window may be converting it.")
                return False
            # A file can be finished without a note of it, right before a crash.
            self.files, _unsure = _journal_resume_filter(journal, self.files, self.output_dir)
        else:
            try:
                journal = _start_batch_journal(
                    self.opts.base_dir or self.output_dir, self.output_dir, self.opts, "", self.files,
                    job={
                        "source": str(self.opts.base_dir or self.output_dir),
                        "output": str(self.output_dir),
                        "options": _options_to_job(self.opts),
                        "workers": self.workers,
                        "frames": self.frames,
                    },
                )
            except OSError as exc:
                self.log.emit(f"[WARN] This batch can't be resumed after a crash: {exc}")
                return True
        self.opts = replace(
            self.opts, journal_batch_id=journal["batch_id"], journal_output_root=self.output_dir,
        )
        return True

    def _convert_one(self, f: Path, seq_i: int) -> ConvertResult:
        result = convert_file(f, self.output_dir, seq=seq_i, opts=self.opts)
        if self.verify_quality and result.success and not result.skipped and result.dst:
            line = _verify_quality(result.src_trash_path or result.src, result.dst)
            if line:
                result.warnings.append(f"verify: {line}")
        return result

    def _close_journal(self):
        opened = _OPEN_JOURNALS.get(self.opts.journal_batch_id)
        if opened is None:
            return
        left = _journal_files_left(opened.journal)
        _set_batch_journal_status(self.opts, "interrupted" if left else "completed")
        if not left:
            _delete_batch_journal(opened.path)

    def _convert_all(self, results: list[ConvertResult]):
        if self.opts.cpu_priority == "low":
            _set_process_priority_low()
        total = len(self.files)
        done = 0
        queued = 0

        self.log.emit(f"Starting conversion of {total} files with {self.workers} workers...")

        if self.frames in ("all", "animate"):
            animated_files = [f for f in self.files if count_frames(f) > 1]
            if animated_files:
                self.log.emit(
                    f"[multi-frame] {len(animated_files)} sources have >1 frame; "
                    f"--frames={self.frames} active"
                )
                for f in animated_files:
                    self._pause_event.wait()
                    if self._stop_event.is_set():
                        break
                    self.current_file.emit(f.name)
                    r = _convert_animated_or_sequence(
                        f, self.output_dir, self.opts.fmt,
                        extract_frames=(self.frames == "all"),
                        base_dir=self.opts.base_dir,
                        preserve_structure=self.opts.preserve_structure,
                        jpeg_quality=self.opts.jpeg_quality,
                        strip_metadata=not self.opts.preserve_metadata,
                        opts=self.opts,
                    )
                    results.append(r)
                    done += 1
                    self.progress.emit(done, total)
                    self.file_done.emit(r)
                    if r.success:
                        self.log.emit(f"[OK*] {f.name} -> {r.dst.name}{_source_note(r)}")
                    elif r.skipped:
                        self.log.emit(f"[SKIP*] {f.name}")
                    else:
                        self.log.emit(f"[FAIL*] {f.name}: {r.error}")
                    for warn in r.warnings:
                        self.log.emit(f"[WARN] {f.name}: {warn}")
                animated_set = set(animated_files)
                self.files = [f for f in self.files if f not in animated_set]
                total = len(self.files) + done

        max_inflight = self.workers * 2
        file_iter = iter(_number_files(
            self.opts.journal_batch_id if self.resume_from else None, self.files,
        ))

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures: dict = {}

            def _submit_batch():
                nonlocal queued
                while len(futures) < max_inflight:
                    if self._stop_event.is_set():
                        return
                    try:
                        seq_i, f = next(file_iter)
                    except StopIteration:
                        return
                    self.current_file.emit(f.name)
                    fut = pool.submit(self._convert_one, f, seq_i)
                    futures[fut] = f
                    queued += 1

            _submit_batch()
            stopping = False

            while futures:
                self._pause_event.wait()
                if self._stop_event.is_set() and not stopping:
                    # Running files finish and count. They may already have
                    # replaced or recycled their source.
                    stopping = True
                    for fut in list(futures):
                        if fut.cancel():
                            del futures[fut]
                    self.log.emit(
                        f"Stopping. {done} done, {len(futures)} still finishing, "
                        f"{max(0, total - done - len(futures))} not started."
                    )

                completed = []
                for fut in list(futures):
                    if fut.done():
                        completed.append(fut)
                if not completed:
                    time.sleep(0.02)
                    continue

                for fut in completed:
                    try:
                        result = fut.result()
                    except Exception as exc:
                        f = futures[fut]
                        result = ConvertResult(src=f, size_before=0)
                        result.error = str(exc)
                    del futures[fut]
                    _journal_record_result(self.opts, result)
                    results.append(result)
                    done += 1
                    self.progress.emit(done, total)
                    self.file_done.emit(result)

                    if result.skipped:
                        self.log.emit(f"[SKIP] {result.src.name}")
                    elif result.success:
                        saved = result.size_before - result.size_after
                        pct = (saved / result.size_before * 100) if result.size_before else 0
                        self.log.emit(
                            f"[OK] {result.src.name} -> {result.dst.name}  "
                            f"({_fmt_size(result.size_before)} -> {_fmt_size(result.size_after)}, "
                            f"{pct:+.1f}%)  [{result.elapsed:.2f}s]{_source_note(result)}"
                        )
                    else:
                        self.log.emit(f"[FAIL] {result.src.name}: {result.error}")

                    for warn in result.warnings:
                        self.log.emit(f"[WARN] {result.src.name}: {warn}")

                _submit_batch()


class _UndoWorker(QThread):
    """Take back an in-place batch, newest file first."""

    progress = pyqtSignal(int, int)      # current, total
    undone = pyqtSignal(list, list)      # ConvertResults taken back, problem texts

    def __init__(self, results: list[ConvertResult]):
        super().__init__()
        self._results = list(results)

    def run(self):
        back, problems = [], []
        for number, result in enumerate(reversed(self._results), start=1):
            try:
                done, note = _undo_in_place(result)
            except OSError as exc:
                done, note = False, str(exc)
            if done:
                back.append(result)
            if note:
                problems.append(f"{result.src.name}: {note}")
            self.progress.emit(number, len(self._results))
        self.undone.emit(back, problems)


class ScanWorker(QThread):
    scan_done = pyqtSignal(object)  # ScanResult
    log = pyqtSignal(str)
    scan_progress = pyqtSignal(int, int, str, int)  # total_count, total_bytes, dir_path, dir_file_count

    def __init__(self, directory, recursive, extensions=None,
                 exclude_patterns=None, max_file_size=None):
        super().__init__()
        self.directory = Path(directory)
        self.recursive = recursive
        self.extensions = extensions
        self.exclude_patterns = exclude_patterns or []
        self.max_file_size = max_file_size
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()
        self.requestInterruption()

    def run(self):
        if self._stop_event.is_set():
            return
        self.log.emit(f"Scanning{' recursively' if self.recursive else ''}: {self.directory}")
        result = scan_directory(
            self.directory, self.recursive, self.extensions,
            exclude_patterns=self.exclude_patterns,
            max_file_size=self.max_file_size,
            cancel_check=self._stop_event.is_set,
            on_progress=lambda count, size, d, dc: self.scan_progress.emit(count, size, d, dc),
        )
        if self._stop_event.is_set():
            return
        self.log.emit(
            f"Found {len(result.files)} supported files "
            f"({_fmt_size(result.total_size)}) in {result.elapsed:.2f}s"
        )
        self.scan_done.emit(result)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _fmt_size(b: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"


def _size_or_zero(path: Path) -> int:
    """Return a file size without failing if a scanned path vanishes."""
    try:
        return int(Path(path).stat().st_size)
    except (OSError, ValueError):
        return 0


def _safe_history_int(value, default: int = 0) -> int:
    """Coerce a history number without letting foreign JSON break the UI."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _fmt_eta(seconds: float) -> str:
    """Format seconds as human-readable ETA string."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    m, s = divmod(int(seconds), 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _local_paths(mime) -> list[Path]:
    """Files and folders in a drop or on the clipboard."""
    return [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]


def _pictures_dir() -> Path:
    from PyQt6.QtCore import QStandardPaths
    where = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
    return Path(where) if where else Path.home()


def _remove_old_files(folder: Path, pattern: str, days: float) -> None:
    """Tidy one of the app's own cache folders."""
    for path in folder.glob(pattern):
        try:
            if time.time() - path.stat().st_mtime > days * 86400:
                path.unlink()
        except OSError as exc:
            _diag_log(f"couldn't remove {path.name}: {exc}", level="WARNING")


def _open_path(path: str):
    """Open a file/folder in the native file manager (cross-platform)."""
    if platform.system() == "Windows":
        os.startfile(path)
    elif platform.system() == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def _create_app_icon(pixel_size: int = 64) -> QIcon:
    """Load the packaged ImgConverter mark, with a vector fallback."""
    asset_icon = QIcon(str(_branding_icon_path()))
    if not asset_icon.isNull():
        return asset_icon

    pixel_size = max(16, int(pixel_size))
    scale = pixel_size / 64.0
    q = lambda value: int(round(value * scale))
    pm = QPixmap(pixel_size, pixel_size)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(CAT["blue"]))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(q(2), q(2), q(60), q(60), q(14), q(14))

    mark = QPainterPath()
    mark.moveTo(q(16), q(43))
    mark.lineTo(q(16), q(22))
    mark.quadTo(q(16), q(18), q(20), q(18))
    mark.lineTo(q(39), q(18))
    mark.quadTo(q(43), q(18), q(43), q(22))
    mark.lineTo(q(43), q(29))
    mark.lineTo(q(37), q(29))
    mark.lineTo(q(37), q(24))
    mark.lineTo(q(22), q(24))
    mark.lineTo(q(22), q(37))
    mark.lineTo(q(28), q(31))
    mark.lineTo(q(34), q(38))
    mark.lineTo(q(38), q(34))
    mark.lineTo(q(43), q(39))
    mark.lineTo(q(43), q(31))
    mark.lineTo(q(54), q(40))
    mark.lineTo(q(43), q(50))
    mark.lineTo(q(43), q(46))
    mark.lineTo(q(20), q(46))
    mark.quadTo(q(16), q(46), q(16), q(43))
    mark.closeSubpath()
    p.setBrush(QColor(CAT["crust"]))
    p.drawPath(mark)
    p.end()
    return QIcon(pm)


def _create_line_icon(name: str, color: str | None = None, size: int = 20) -> QIcon:
    """Create a consistent, theme-aware line icon without platform glyph drift."""
    pm = QPixmap(size, size)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color or CAT["subtext1"]))
    pen.setWidthF(max(1.5, size / 12))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    s = size

    def _line(x1, y1, x2, y2):
        p.drawLine(int(x1), int(y1), int(x2), int(y2))

    if name in {"folder", "file-manager"}:
        _line(s * 0.14, s * 0.34, s * 0.40, s * 0.34)
        _line(s * 0.14, s * 0.34, s * 0.14, s * 0.76)
        _line(s * 0.14, s * 0.76, s * 0.86, s * 0.76)
        _line(s * 0.86, s * 0.76, s * 0.86, s * 0.43)
        _line(s * 0.86, s * 0.43, s * 0.47, s * 0.43)
        _line(s * 0.40, s * 0.34, s * 0.47, s * 0.43)
    elif name == "scan":
        p.drawEllipse(int(s * 0.16), int(s * 0.14), int(s * 0.48), int(s * 0.48))
        _line(s * 0.57, s * 0.57, s * 0.84, s * 0.84)
    elif name == "refresh":
        p.drawArc(int(s * 0.16), int(s * 0.16), int(s * 0.68), int(s * 0.68), 25 * 16, 295 * 16)
        _line(s * 0.70, s * 0.14, s * 0.84, s * 0.28)
        _line(s * 0.84, s * 0.28, s * 0.66, s * 0.31)
    elif name in {"check", "apply"}:
        _line(s * 0.18, s * 0.52, s * 0.40, s * 0.74)
        _line(s * 0.40, s * 0.74, s * 0.82, s * 0.28)
    elif name == "trash":
        p.drawRoundedRect(int(s * 0.25), int(s * 0.30), int(s * 0.50), int(s * 0.56), 2, 2)
        _line(s * 0.18, s * 0.26, s * 0.82, s * 0.26)
        _line(s * 0.38, s * 0.16, s * 0.62, s * 0.16)
        _line(s * 0.42, s * 0.42, s * 0.42, s * 0.72)
        _line(s * 0.58, s * 0.42, s * 0.58, s * 0.72)
    elif name == "add-folder":
        _line(s * 0.12, s * 0.34, s * 0.36, s * 0.34)
        _line(s * 0.12, s * 0.34, s * 0.12, s * 0.78)
        _line(s * 0.12, s * 0.78, s * 0.70, s * 0.78)
        _line(s * 0.36, s * 0.34, s * 0.44, s * 0.43)
        _line(s * 0.44, s * 0.43, s * 0.70, s * 0.43)
        _line(s * 0.78, s * 0.50, s * 0.78, s * 0.82)
        _line(s * 0.62, s * 0.66, s * 0.94, s * 0.66)
    elif name == "history":
        p.drawArc(int(s * 0.14), int(s * 0.14), int(s * 0.70), int(s * 0.70), 35 * 16, 285 * 16)
        _line(s * 0.16, s * 0.18, s * 0.16, s * 0.42)
        _line(s * 0.16, s * 0.18, s * 0.38, s * 0.18)
        _line(s * 0.50, s * 0.30, s * 0.50, s * 0.51)
        _line(s * 0.50, s * 0.51, s * 0.66, s * 0.60)
    elif name == "watch":
        p.drawArc(int(s * 0.10), int(s * 0.26), int(s * 0.80), int(s * 0.56), 20 * 16, 140 * 16)
        p.drawArc(int(s * 0.10), int(s * 0.18), int(s * 0.80), int(s * 0.56), 200 * 16, 140 * 16)
        p.drawEllipse(int(s * 0.41), int(s * 0.41), int(s * 0.18), int(s * 0.18))
    elif name == "plugins":
        for x, y in ((0.16, 0.16), (0.56, 0.16), (0.16, 0.56), (0.56, 0.56)):
            p.drawRoundedRect(int(s * x), int(s * y), int(s * 0.28), int(s * 0.28), 2, 2)
    elif name == "more":
        p.setBrush(QColor(color or CAT["subtext1"]))
        for x in (0.25, 0.50, 0.75):
            p.drawEllipse(int(s * x - 1.5), int(s * 0.5 - 1.5), 3, 3)
    elif name == "play":
        _line(s * 0.34, s * 0.22, s * 0.34, s * 0.78)
        _line(s * 0.34, s * 0.22, s * 0.76, s * 0.50)
        _line(s * 0.76, s * 0.50, s * 0.34, s * 0.78)
    elif name == "pause":
        _line(s * 0.36, s * 0.24, s * 0.36, s * 0.76)
        _line(s * 0.64, s * 0.24, s * 0.64, s * 0.76)
    elif name in {"cancel", "clear"}:
        _line(s * 0.25, s * 0.25, s * 0.75, s * 0.75)
        _line(s * 0.75, s * 0.25, s * 0.25, s * 0.75)
    elif name == "export":
        _line(s * 0.18, s * 0.62, s * 0.18, s * 0.82)
        _line(s * 0.18, s * 0.82, s * 0.82, s * 0.82)
        _line(s * 0.82, s * 0.82, s * 0.82, s * 0.62)
        _line(s * 0.50, s * 0.16, s * 0.50, s * 0.64)
        _line(s * 0.34, s * 0.48, s * 0.50, s * 0.64)
        _line(s * 0.66, s * 0.48, s * 0.50, s * 0.64)
    elif name == "paste":
        p.drawRoundedRect(int(s * 0.22), int(s * 0.24), int(s * 0.58), int(s * 0.62), 2, 2)
        p.drawRoundedRect(int(s * 0.34), int(s * 0.12), int(s * 0.34), int(s * 0.22), 2, 2)
    elif name == "similar":
        p.drawRoundedRect(int(s * 0.16), int(s * 0.22), int(s * 0.50), int(s * 0.50), 2, 2)
        p.drawRoundedRect(int(s * 0.34), int(s * 0.36), int(s * 0.50), int(s * 0.50), 2, 2)
    else:
        p.drawEllipse(int(s * 0.18), int(s * 0.18), int(s * 0.64), int(s * 0.64))

    p.end()
    return QIcon(pm)


# ── Conversion Presets ────────────────────────────────────────────────────────

USER_CACHE_DIR = Path.home() / ".cache" / "imgconverter"
USER_CONFIG_DIR = Path.home() / ".imgconverter"
USER_PRESET_DIR = USER_CONFIG_DIR / "presets"
USER_LOG_PATH = USER_CACHE_DIR / "imgconverter.log"
BATCH_HISTORY_PATH = USER_CACHE_DIR / "batch-history.json"
BATCH_HISTORY_SCHEMA = 1
BATCH_HISTORY_LIMIT = 200

# QSettings shape version — bump when on-disk settings layout changes so the
# migration in _maybe_migrate_settings() runs once on startup.
SETTINGS_SCHEMA = 4
PRESET_SCHEMA_VERSION = 2
WATCH_PROFILES_SCHEMA = 1
QUEUE_SCHEMA = 1
HASH_CACHE_SCHEMA = 2
WATCH_STATE_SCHEMA = 1

FORMAT_CHOICES = ("auto", "jpeg", "png", "webp", "avif", "tiff", "jxl", "htj2k")
TIFF_COMPRESSION_CHOICES = ("none", "lzw", "deflate")
RESIZE_MODE_CHOICES = ("max_dim", "scale")
AVIF_CODEC_CHOICES = ("auto", "aom", "rav1e", "svt")
FRAMES_CHOICES = ("first", "all", "animate")
TONE_MAP_CHOICES = ("none", "reinhard", "hable", "clip")


def _preset_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _preset_choice(value, choices: tuple[str, ...], default: str | None = None) -> str | None:
    if value is None:
        return default
    if isinstance(value, int) and 0 <= value < len(choices):
        return choices[value]
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {"jpg": "jpeg", "jpeg_xl": "jxl", "jpegxl": "jxl"}
    normalized = aliases.get(normalized, normalized)
    if normalized in choices:
        return normalized
    return default


def _choice_index(value, choices: tuple[str, ...], default: int = 0) -> int:
    selected = _preset_choice(value, choices)
    return choices.index(selected) if selected in choices else default


def _split_patterns(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).replace("\n", ";").split(";") if p.strip()]


def _resize_from_preset(preset: dict) -> tuple[bool | None, str | None, int | None, str | None]:
    if "resize" in preset and preset["resize"]:
        raw = str(preset["resize"]).strip()
        parts = raw.split(":", 1)
        if len(parts) == 2:
            mode = _preset_choice(parts[0], RESIZE_MODE_CHOICES)
            try:
                value = int(parts[1])
            except ValueError:
                value = None
            if mode and value:
                return True, mode, value, f"{mode}:{value}"
        return True, None, None, raw
    if "resize_enabled" in preset:
        enabled = _preset_bool(preset["resize_enabled"])
        if not enabled:
            return False, None, None, None
        mode = _preset_choice(preset.get("resize_mode", 0), RESIZE_MODE_CHOICES, "max_dim")
        try:
            value = int(preset.get("resize_value", 1920))
        except (TypeError, ValueError):
            value = 1920
        return True, mode, value, f"{mode}:{value}"
    return None, None, None, None


def normalize_preset(preset: dict) -> dict:
    """Normalize legacy GUI-shaped and CLI-shaped preset payloads to CLI keys."""
    norm: dict = {"schema_version": int(preset.get("schema_version", 1) or 1)}
    if "fmt" in preset or "format" in preset:
        raw_fmt = preset.get("format", preset.get("fmt"))
        fmt = _preset_choice(raw_fmt, FORMAT_CHOICES)
        if fmt is None:
            candidate = str(raw_fmt).strip().lower()
            fmt = candidate if candidate in PLUGIN_ENCODERS else "auto"
        norm["format"] = fmt
        if fmt in FORMAT_CHOICES:
            norm["fmt"] = FORMAT_CHOICES.index(fmt)
    simple_keys = {
        "quality": int,
        "workers": int,
        "prefix": str,
        "suffix": str,
        "template": str,
        "report": str,
        "max_file_size": str,
        "dpi": int,
        "icc": str,
        "watermark": str,
        "canvas": str,
        "canvas_bg": str,
        "background": _solid_color,
        "avif_speed": int,
        "max_pixels": int,
        "max_frames": int,
        "max_decode_seconds": float,
        "target_kb": float,
        "target_psnr": float,
        "target_ssimulacra2": float,
        "only_if_smaller": float,
        "watch_interval": float,
        "backend": str,
    }
    for key, caster in simple_keys.items():
        if key in preset and preset[key] not in (None, ""):
            try:
                norm[key] = caster(preset[key])
            except (TypeError, ValueError):
                continue
    if "max_decoded_bytes" in preset:
        raw_max_bytes = preset.get("max_decoded_bytes")
        try:
            parsed_max_bytes = (
                int(raw_max_bytes)
                if isinstance(raw_max_bytes, (int, float))
                else _parse_size_spec(str(raw_max_bytes))
            )
            if parsed_max_bytes is not None:
                norm["max_decoded_bytes"] = parsed_max_bytes
        except (TypeError, ValueError, OverflowError):
            pass
    edit_ints = {
        "brightness": (-100, 100),
        "contrast": (-100, 100),
        "saturation": (-100, 100),
        "sharpness": (0, 100),
        "hue": (0, 360),
        "vignette": (0, 100),
        "grain": (0, 100),
        "border_width": (0, 100),
    }
    for key, (lo, hi) in edit_ints.items():
        raw = preset.get(key, preset.get("border" if key == "border_width" else key))
        if raw not in (None, ""):
            try:
                norm[key] = max(lo, min(hi, int(raw)))
            except (TypeError, ValueError):
                pass
    if preset.get("blur") not in (None, ""):
        try:
            norm["blur"] = max(0.0, min(20.0, float(preset["blur"])))
        except (TypeError, ValueError):
            pass
    for key in ("grayscale", "sepia", "invert"):
        if key in preset:
            norm[key] = _preset_bool(preset[key])
    for key in ("tint", "border_color"):
        if preset.get(key) not in (None, ""):
            norm[key] = str(preset[key])
    if preset.get("adjust_preset"):
        norm["adjust_preset"] = str(preset["adjust_preset"])
    if preset.get("social"):
        social = str(preset["social"]).strip().lower()
        if social in SOCIAL_PRESETS:
            norm["social"] = social
    bool_aliases = {
        "progressive": ("progressive_jpeg", "progressive"),
        "jpegli": ("jpegli",),
        "chroma_420": ("chroma_subsampling", "chroma_420"),
        "lossless": ("lossless_webp", "lossless"),
        "srgb": ("convert_to_srgb", "srgb"),
        "in_place": ("in_place", "inplace"),
        "skip_existing": ("skip_existing",),
        "strip_metadata": ("strip_metadata",),
        "strip_gps": ("strip_gps",),
        "strip_device": ("strip_device",),
        "no_exiftool": ("no_exiftool",),
        "no_keep_dates": ("no_keep_dates",),
        "xmp_sidecar": ("xmp_sidecar", "emit_xmp_sidecar"),
        "recompress": ("recompress", "recompress_lossless"),
        "png_lossy": ("png_lossy",),
        "recursive": ("recursive",),
        "dry_run": ("dry_run",),
        "use_cache": ("use_cache",),
        "clear_cache": ("clear_cache",),
        "resume": ("resume",),
        "watch": ("watch",),
        "use_processes": ("use_processes",),
        "sidecar_history": ("sidecar_history",),
        "verify_quality": ("verify_quality",),
    }
    for dest, aliases in bool_aliases.items():
        for alias in aliases:
            if alias in preset:
                norm[dest] = _preset_bool(preset[alias])
                break
    if "preserve_metadata" in preset:
        norm["strip_metadata"] = not _preset_bool(preset["preserve_metadata"])
    if "metadata" in preset:
        norm["strip_metadata"] = not _preset_bool(preset["metadata"])
    if "no_structure" in preset:
        norm["no_structure"] = _preset_bool(preset["no_structure"])
    elif "preserve_structure" in preset:
        norm["no_structure"] = not _preset_bool(preset["preserve_structure"])
    elif "structure" in preset:
        norm["no_structure"] = not _preset_bool(preset["structure"])
    if "png_level" in preset or "png_compress_level" in preset:
        try:
            norm["png_level"] = int(preset.get("png_level", preset.get("png_compress_level")))
        except (TypeError, ValueError):
            pass
    if "tiff_compression" in preset:
        norm["tiff_compression"] = _preset_choice(preset["tiff_compression"], TIFF_COMPRESSION_CHOICES, "none")
    if "avif_codec" in preset:
        norm["avif_codec"] = _preset_choice(preset["avif_codec"], AVIF_CODEC_CHOICES, "auto")
    if "frames" in preset or "frames_mode" in preset:
        norm["frames"] = _preset_choice(preset.get("frames", preset.get("frames_mode")), FRAMES_CHOICES, "first")
    if "tone_map" in preset:
        norm["tone_map"] = _preset_choice(preset["tone_map"], TONE_MAP_CHOICES, "none")
    enabled, mode, value, resize = _resize_from_preset(preset)
    if enabled is not None:
        norm["resize_enabled"] = enabled
        if resize:
            norm["resize"] = resize
        if mode:
            norm["resize_mode"] = mode
            norm["resize_mode_index"] = RESIZE_MODE_CHOICES.index(mode)
        if value is not None:
            norm["resize_value"] = value
    if "exclude" in preset:
        norm["exclude"] = _split_patterns(preset["exclude"])
    return norm


def _convert_options_from_preset(preset: dict | None, base_dir: Path | None = None) -> ConvertOptions:
    """Build the full conversion boundary used by watch-profile runs."""
    norm = normalize_preset(preset or {})
    strip_fields: set[str] = set()
    if norm.get("strip_metadata"):
        strip_fields.add("all")
    else:
        if norm.get("strip_gps"):
            strip_fields.add("gps")
        if norm.get("strip_device"):
            strip_fields.add("device")

    resize_mode = "none"
    resize_value = int(norm.get("resize_value", 1920))
    if norm.get("resize_enabled", bool(norm.get("resize"))):
        resize_mode = str(norm.get("resize_mode", "max_dim"))

    quality_mode = None
    for key, mode in (
        ("target_kb", "target-kb"),
        ("target_psnr", "target-psnr"),
        ("target_ssimulacra2", "target-ssimulacra2"),
    ):
        if norm.get(key) is not None:
            quality_mode = (mode, float(norm[key]))
            break

    dpi_value = int(norm.get("dpi", 0) or 0)
    edit_base = ADJUST_PRESETS.get(str(norm.get("adjust_preset", "")), {})

    def _edit_num(field: str, lo: int, hi: int) -> int:
        raw = int(norm.get(field, 0) or 0) + int(edit_base.get(field, 0) or 0)
        return max(lo, min(hi, raw))

    canvas = _parse_canvas(str(norm["canvas"])) if norm.get("canvas") else None
    if canvas is None and norm.get("social") in SOCIAL_PRESETS:
        canvas = SOCIAL_PRESETS[norm["social"]]
    return ConvertOptions(
        fmt=str(norm.get("format", "auto")),
        jpeg_quality=int(norm.get("quality", 92)),
        preserve_metadata="all" not in strip_fields,
        preserve_structure=not bool(norm.get("no_structure", False)),
        base_dir=base_dir,
        in_place=bool(norm.get("in_place", False)),
        skip_existing=bool(norm.get("skip_existing", False)),
        resize_mode=resize_mode,
        resize_value=resize_value,
        prefix=str(norm.get("prefix", "")),
        suffix=str(norm.get("suffix", "")),
        lossless_webp=bool(norm.get("lossless", False)),
        progressive_jpeg=bool(norm.get("progressive", False)),
        jpegli=bool(norm.get("jpegli", False)),
        chroma_subsampling=bool(norm.get("chroma_420", False)),
        convert_to_srgb=bool(norm.get("srgb", False)),
        tiff_compression=str(norm.get("tiff_compression", "none")),
        png_compress_level=int(norm.get("png_level", 6)),
        use_exiftool=not bool(norm.get("no_exiftool", False)),
        keep_dates=not bool(norm.get("no_keep_dates", False)),
        name_template=str(norm["template"]) if norm.get("template") else None,
        only_if_smaller_pct=float(norm["only_if_smaller"]) if norm.get("only_if_smaller") is not None else None,
        dpi=(dpi_value, dpi_value) if dpi_value > 0 else None,
        icc_override=str(norm["icc"]) if norm.get("icc") else None,
        emit_xmp_sidecar=bool(norm.get("xmp_sidecar", False)),
        recompress_lossless=bool(norm.get("recompress", False)),
        quality_mode=quality_mode,
        watermark=str(norm["watermark"]) if norm.get("watermark") else None,
        canvas=canvas,
        canvas_bg=str(norm.get("canvas_bg", "transparent")),
        background=str(norm.get("background", "white")),
        tone_map=str(norm.get("tone_map", "none")),
        avif_speed=int(norm.get("avif_speed", 6)),
        avif_codec=str(norm.get("avif_codec", "auto")),
        png_lossy=bool(norm.get("png_lossy", False)),
        backend=str(norm.get("backend", "pillow")),
        cpu_priority=str(norm.get("cpu_priority", "normal")),
        max_pixels=int(norm.get("max_pixels", DEFAULT_MAX_PIXELS)),
        max_decoded_bytes=int(norm.get("max_decoded_bytes", DEFAULT_MAX_DECODED_BYTES)),
        max_frames=int(norm.get("max_frames", DEFAULT_MAX_FRAMES)),
        max_decode_seconds=float(norm.get("max_decode_seconds", DEFAULT_MAX_DECODE_SECONDS)),
        strip_fields=frozenset(strip_fields),
        brightness=_edit_num("brightness", -100, 100),
        contrast=_edit_num("contrast", -100, 100),
        saturation=_edit_num("saturation", -100, 100),
        sharpness=_edit_num("sharpness", 0, 100),
        blur=max(0.0, min(20.0, float(norm.get("blur", 0.0) or 0.0))),
        hue=_edit_num("hue", 0, 360),
        grayscale=bool(norm.get("grayscale", False)) or bool(edit_base.get("grayscale", False)),
        sepia=bool(norm.get("sepia", False)) or bool(edit_base.get("sepia", False)),
        invert=bool(norm.get("invert", False)) or bool(edit_base.get("invert", False)),
        vignette=_edit_num("vignette", 0, 100),
        grain=_edit_num("grain", 0, 100),
        tint=str(norm.get("tint") or edit_base.get("tint") or "") or None,
        border_width=_edit_num("border_width", 0, 100),
        border_color=str(norm.get("border_color", "#ffffff")),
    )



_diag_log_lock = threading.Lock()

def _diag_log(message: str, level: str = "INFO"):
    """Append a timestamped line to ~/.cache/imgconverter/imgconverter.log.

    Best-effort: failures (disk full, permission denied) are swallowed so
    diagnostics never break the converter. A lock serializes rotation + write
    so concurrent threads don't lose lines during rename.
    """
    try:
        USER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with _diag_log_lock:
            try:
                if USER_LOG_PATH.exists() and USER_LOG_PATH.stat().st_size > 5_000_000:
                    rotated = USER_LOG_PATH.with_suffix(".log.1")
                    if rotated.exists():
                        rotated.unlink()
                    USER_LOG_PATH.rename(rotated)
            except OSError:
                pass
            from datetime import datetime
            with USER_LOG_PATH.open("a", encoding="utf-8", errors="replace") as fp:
                fp.write(f"[{datetime.now().isoformat(timespec='seconds')}] {level} {message}\n")
    except Exception:
        pass


CRASH_LOGS_KEPT = 10
_native_crash_file = None


def _crash_dir() -> Path:
    return USER_LOG_PATH.parent / "crashes"


_PATH_START = re.compile(r"[A-Za-z]:[\\/]|\\\\|/")
# C:\a, C:a\b (relative to the drive's current folder), \\server and /a/b.
_BARE_PATH = re.compile(
    r"""(?:(?<![A-Za-z])[A-Za-z]:(?:[\\/]|(?=[^\s\\/:"'<>|*?]+[\\/]))|\\\\(?=\w)|(?<![\w.~:/\\<>])/(?=[^"\n/]+/))[^"<>|*?\n]*""")
# Photos/Jane Doe/x.jpg. Only the first folder has to be free of spaces.
_RELATIVE_PATH = re.compile(r"""(?<![\w.~:/\\<>'"-])[^\s\\/:"'<>|*?]+(?:[\\/]+[^\\/:"<>|*?\n]+)+""")
_FILE_NAME = re.compile(r"[^\\/]*?\.(?=\d*[A-Za-z])\w{1,8}(?!\w)")


def _quoted_paths(line: str) -> list[tuple[int, int]]:
    """Where each quoted path in a line opens and closes, found in one pass.

    A path closes at the first matching quote that doesn't run into a word and
    has no path separator between it and the next quote, so an apostrophe in a
    folder name doesn't close it early. A regular expression for this rule
    took seconds on a long line of quotes and slashes.
    """
    size = len(line)
    closing = {"'": [size] * (size + 1), '"': [size] * (size + 1)}
    clean = True  # no separator between here and the next quote to the right
    for at in range(size - 1, -1, -1):
        char = line[at]
        closing["'"][at] = closing["'"][at + 1]
        closing['"'][at] = closing['"'][at + 1]
        if char in "'\"":
            follows = line[at + 1:at + 2]
            if clean and not (follows.isalnum() or follows == "_"):
                closing[char][at] = at
            clean = True
        elif char in "\\/":
            clean = False
    found, at = [], 0
    while at < size:
        char = line[at]
        if char in "'\"" and (start := _PATH_START.match(line, at + 1)):
            end = closing[char][start.end()]
            if end < size:
                found.append((at, end))
                at = end
        at += 1
    return found


def _redact_traceback(text: str) -> str:
    """Take folder names out of error messages and log lines. Lines that point into the code stay readable."""
    def shorten(path: str, quoted: bool) -> str:
        last = re.split(r"[\\/]", path)[-1]
        if name := _FILE_NAME.match(last):
            return f"<path>{os.sep}{name[0] if quoted else last}"
        # It may be a folder. Without quotes its name can run into the message.
        return "<path>" if quoted else "<path>" + (re.search(r"[:;,)'].*|$", last)[0])

    def relative(found) -> str:
        # "files/sec" and "JPEG/PNG" aren't paths: only a file name at the end says so.
        last = re.split(r"[\\/]", found[0])[-1]
        return f"<path>{os.sep}{last}" if _FILE_NAME.match(last) else found[0]

    lines = []
    for line in text.splitlines():
        if not line.lstrip().startswith('File "'):
            if "'" in line or '"' in line:
                pieces, done = [], 0
                for start, end in _quoted_paths(line):
                    pieces += [line[done:start + 1], shorten(line[start + 1:end], True)]
                    done = end
                line = "".join(pieces) + line[done:]
            line = _BARE_PATH.sub(lambda found: shorten(found[0], False), line)
            line = _RELATIVE_PATH.sub(relative, line)
        lines.append(_redact_text(line))
    return "\n".join(lines) + "\n"


def _save_crash_log(details: str) -> Path | None:
    """Write a crash log for a bug report. It stays on this computer."""
    from datetime import datetime
    now = datetime.now()
    head = (
        f"ImgConverter {APP_VERSION}{' (packaged)' if _is_frozen() else ''}\n"
        f"Python {platform.python_version()}, {platform.platform()}\n"
        f"{now.isoformat(timespec='seconds')}\n\n"
    )
    try:
        _crash_dir().mkdir(parents=True, exist_ok=True)
        # Before Python 3.13 the Windows clock moves about every 0.5 ms, so two
        # crashes can get the same time. The number after it keeps both.
        for number in range(100):
            path = _crash_dir() / f"crash-{now:%Y%m%d-%H%M%S-%f}-{number:02d}.txt"
            try:
                with open(path, "x", encoding="utf-8", errors="replace") as file:
                    file.write(head + _redact_traceback(details))
                break
            except FileExistsError:
                continue
        else:
            return None
        for old in sorted(path.parent.glob("crash-*.txt"))[:-CRASH_LOGS_KEPT]:
            old.unlink(missing_ok=True)
    except OSError:
        return None
    return path


def _high_contrast(app) -> bool:
    """True when Windows (or the desktop) asks for high contrast colors."""
    hints = getattr(app.styleHints(), "accessibility", None)
    return hints is not None and hints().contrastPreference() == Qt.ContrastPreference.HighContrast


_SYSTEM_STYLE: list[str] = []


def _apply_app_theme(app) -> None:
    """The dark theme, or the system's own colors under high contrast."""
    if not _SYSTEM_STYLE:
        _SYSTEM_STYLE.append(app.style().name())
    if _high_contrast(app):
        app.setStyleSheet("")
        app.setStyle(_SYSTEM_STYLE[0])
        app.setPalette(app.style().standardPalette())
        return
    app.setStyle("Fusion")
    app.setStyleSheet(_style_with_check_mark())

    # Dark palette fallback
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(CAT["base"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(CAT["text"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(CAT["crust"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(CAT["surface0"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(CAT["text"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(CAT["surface0"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(CAT["text"]))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(CAT["overlay2"]))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(CAT["surface0"]))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(CAT["text"]))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(CAT["blue"]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(CAT["crust"]))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(CAT["overlay2"]))
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.Highlight,
        QColor(CAT["surface2"]),
    )
    app.setPalette(palette)


def _style_with_check_mark() -> str:
    """The stylesheet, with a check mark. A checkbox with a styled outline loses Qt's own."""
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QPolygonF

    folder = USER_CACHE_DIR / "style"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return STYLESHEET
    for scale, name in ((1, "check.png"), (2, "check@2x.png")):
        pixmap = QPixmap(14 * scale, 14 * scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(CAT["crust"]), 2.2 * scale)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QPolygonF([
            QPointF(3 * scale, 7.5 * scale), QPointF(6 * scale, 10.5 * scale),
            QPointF(11 * scale, 3.5 * scale),
        ]))
        painter.end()
        if not pixmap.save(str(folder / name), "PNG"):
            return STYLESHEET
    return STYLESHEET + (
        f'QCheckBox::indicator:checked {{ image: url("{(folder / "check.png").as_posix()}"); }}\n'
    )


def _install_crash_handler(show: Callable[[str, Path | None], None]) -> None:
    """Log errors nothing else caught, then call ``show`` with the error and the log's path.

    Without this, Qt ends the whole app when a button's code fails.
    """
    seen = set()

    def handle(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        if sys.stderr is not None:
            sys.__excepthook__(exc_type, exc, tb)
        frames = traceback.extract_tb(tb)
        where = (exc_type, frames[-1].filename, frames[-1].lineno) if frames else (exc_type,)
        if where in seen:  # a failing repaint would write hundreds of logs
            return
        seen.add(where)
        path = _save_crash_log("".join(traceback.format_exception(exc_type, exc, tb)))
        error = _redact_traceback(f"{exc_type.__name__}: {exc}").strip()
        _diag_log(f"unexpected error: {error}", level="ERROR")
        show(error, path)

    def handle_in_thread(args):
        if args.exc_type is not SystemExit:
            handle(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = handle
    threading.excepthook = handle_in_thread


def _forget_native_crashes() -> None:
    """Drop what was logged when the app ends normally. Windows reports harmless errors too."""
    import faulthandler
    faulthandler.disable()
    _native_crash_file.close()
    with contextlib.suppress(OSError):
        os.unlink(_native_crash_file.name)


def _log_native_crashes() -> None:
    """Have Python write where it was when an image codec takes the whole app down."""
    global _native_crash_file
    import faulthandler
    folder = _crash_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for left in folder.glob("native-*.txt"):
            with contextlib.suppress(OSError):  # still open in another window
                details = left.read_text(encoding="utf-8", errors="replace")
                left.unlink()
                if details.strip():
                    _save_crash_log(details)
        _native_crash_file = open(folder / f"native-{os.getpid()}.txt", "w", encoding="utf-8")
        faulthandler.enable(file=_native_crash_file)
        atexit.register(_forget_native_crashes)
    except OSError as exc:
        _diag_log(f"native crash log unavailable: {exc}", level="WARNING")


def _redaction_replacements() -> dict[str, str]:
    replacements: dict[str, str] = {}
    try:
        home = Path.home()
        for token in {str(home), home.as_posix()}:
            if token and len(token) > 2:
                replacements[token] = "~"
    except Exception:
        pass
    for var, label in (
        ("USERPROFILE", "~"),
        ("HOME", "~"),
        ("LOCALAPPDATA", "<localappdata>"),
        ("APPDATA", "<appdata>"),
        ("TEMP", "<temp>"),
        ("TMP", "<temp>"),
    ):
        token = os.environ.get(var)
        if not token or len(token) <= 2:
            continue
        replacements[token] = label
        replacements[token.replace("\\", "/")] = label
    # Error messages quote a path with every backslash doubled.
    for token, label in list(replacements.items()):
        replacements[token.replace("\\", "\\\\")] = label
    return dict(sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True))


def _redact_text(value: str) -> str:
    """Redact local user paths from support diagnostics."""
    text = str(value)
    for token, replacement in _redaction_replacements().items():
        text = text.replace(token, replacement)
    return text


def _redact_history_path(value: str | Path | None) -> str | None:
    if value is None:
        return None
    try:
        raw = Path(value)
        text = _redact_text(str(raw))
        if raw.is_absolute() and text == str(raw):
            return f"<path>{os.sep}{raw.name}" if raw.name else "<path>"
        return text
    except Exception:
        return _redact_text(str(value))


_next_state_quarantine_path = _state.quarantine_path
_quarantine_persisted_state = _state.quarantine
_read_persisted_json = _state.read_versioned_json
_newer_state_on_disk = _state.newer_schema_on_disk
# Looked up when it logs, so a replaced _diag_log gets the lines too.
_state.set_logger(lambda message, level="INFO": _diag_log(message, level=level))


def _empty_memory_sample() -> dict[str, object]:
    """Return the explicit no-sample shape used by evidence payloads."""
    return {
        "sampled": False,
        "available": False,
        "method": None,
        "current_bytes": None,
        "peak_bytes": None,
        "note": "Optional Python allocation sample; native codec memory is not measured.",
    }


def _start_optional_memory_sample(enabled: bool):
    """Start low-overhead Python allocation sampling only for report requests."""
    if not enabled:
        return None
    try:
        import tracemalloc

        started_here = not tracemalloc.is_tracing()
        if started_here:
            tracemalloc.start()
        return tracemalloc, started_here
    except Exception:
        return None


def _finish_optional_memory_sample(sampler) -> dict[str, object]:
    if sampler is None:
        return _empty_memory_sample()
    tracemalloc, started_here = sampler
    try:
        current, peak = tracemalloc.get_traced_memory()
        sample = {
            "sampled": True,
            "available": True,
            "method": "tracemalloc",
            "current_bytes": int(current),
            "peak_bytes": int(peak),
            "note": "Python allocation sample; native codec memory is not measured.",
        }
    except Exception:
        sample = _empty_memory_sample()
    if started_here:
        try:
            tracemalloc.stop()
        except Exception:
            pass
    return sample


def _evidence_dimensions(value) -> list[int] | None:
    if not value:
        return None
    try:
        width, height = int(value[0]), int(value[1])
    except (TypeError, ValueError, IndexError):
        return None
    return [width, height] if width > 0 and height > 0 else None


def _report_dimensions_from_path(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        with _open_picture(path) as image:
            width, height = image.size
            return int(width), int(height)
    except Exception:
        return None


def _redact_report_message(value, paths: tuple[Path, ...] = ()) -> str:
    text = _redact_text(str(value))
    for path in paths:
        redacted = _redact_history_path(path)
        if redacted:
            text = text.replace(str(path), redacted)
            try:
                text = text.replace(str(Path(path).resolve(strict=False)), redacted)
            except (OSError, RuntimeError, ValueError):
                pass
    return text[:1000]


def build_json_report(
    results, *, input_dir, output_dir, fmt, backend, quality, workers,
    total, ok, skipped, failed, cancelled, elapsed, memory=None,
) -> dict:
    """The JSON report that --report writes and the window exports."""
    warnings = [
        _redact_report_message(warning, (result.src, result.dst))
        for result in results
        for warning in result.warnings
    ]
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "evidence_schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
        "native_codecs": _native_codec_versions(),
        "performance": {
            "schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
            "format": fmt,
            "backend": backend,
            "bytes": {
                "input": sum(int(result.size_before or 0) for result in results),
                "output": sum(int(result.size_after or 0) for result in results),
            },
            "elapsed_seconds": round(elapsed, 6),
            "warnings": warnings,
            "memory": memory,
        },
        "summary": {
            "version": APP_VERSION,
            "input": _redact_history_path(input_dir),
            "output": _redact_history_path(output_dir),
            "format": fmt,
            "backend": backend,
            "quality": quality,
            "workers": workers,
            "total": total,
            "ok": ok,
            "skipped": skipped,
            "failed": failed,
            "cancelled": cancelled,
            "elapsed_seconds": elapsed,
            "files_per_second": ok / elapsed if elapsed > 0 else 0,
            "warnings": warnings,
        },
        "files": [
            {
                "src": _redact_history_path(r.src),
                "dst": _redact_history_path(r.dst),
                "ok": r.success,
                "skipped": r.skipped,
                "format": r.format or fmt,
                "backend": r.backend or backend,
                "size_in": r.size_before,
                "size_out": r.size_after,
                "elapsed": r.elapsed,
                "src_deleted": r.src_deleted,
                "src_replaced": r.src_replaced,
                "src_kept_reason": r.src_kept_reason or None,
                "metadata": r.metadata_report,
                "error": _redact_report_message(r.error, (r.src, r.dst)) or None,
                "error_code": r.error_code,
                "warnings": [
                    _redact_report_message(warning, (r.src, r.dst))
                    for warning in r.warnings
                ],
                "evidence": _result_performance_evidence(
                    r,
                    default_format=fmt,
                    default_backend=backend,
                ),
            }
            for r in results
        ],
    }


def _result_performance_evidence(
    result: ConvertResult,
    *,
    default_format: str | None = None,
    default_backend: str | None = None,
    memory: dict[str, object] | None = None,
) -> dict[str, object]:
    paths = tuple(path for path in (result.src, result.dst) if path is not None)
    dimensions_in = result.dimensions_in or _report_dimensions_from_path(result.src)
    dimensions_out = result.dimensions_out or _report_dimensions_from_path(result.dst)
    return {
        "schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
        "format": result.format or default_format,
        "backend": result.backend or default_backend,
        "dimensions": {
            "input": _evidence_dimensions(dimensions_in),
            "output": _evidence_dimensions(dimensions_out),
        },
        "bytes": {
            "input": int(result.size_before or 0),
            "output": int(result.size_after or 0),
        },
        "elapsed_seconds": round(float(result.elapsed or 0.0), 6),
        "warnings": [_redact_report_message(warning, paths) for warning in result.warnings],
        "memory": memory if memory is not None else _empty_memory_sample(),
    }


@contextmanager
def _batch_history_lock():
    """Serialize batch-history read-modify-write operations across processes."""
    lock_path = BATCH_HISTORY_PATH.with_name(BATCH_HISTORY_PATH.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0)
        lock_file.write(b"\0")
        lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_batch_history_unlocked() -> tuple[list[dict], str]:
    """Read history and return its migration status."""
    data, status, _schema = _read_persisted_json(
        BATCH_HISTORY_PATH,
        "batch history",
        BATCH_HISTORY_SCHEMA,
        allow_legacy_list=True,
    )
    if status in {"missing", "unsupported", "corrupt", "unreadable"}:
        return [], status
    if isinstance(data, dict):
        records = data.get("records", [])
    else:
        records = data
    if not isinstance(records, list):
        _quarantine_persisted_state(BATCH_HISTORY_PATH, "batch history")
        return [], "corrupt"
    return [r for r in records if isinstance(r, dict)], status


def _load_batch_history() -> list[dict]:
    records, status = _read_batch_history_unlocked()
    if status == "legacy":
        try:
            _write_batch_history(records)
        except OSError:
            _diag_log("batch history migration write failed", level="WARNING")
    return records


def _write_batch_history(records: list[dict]) -> None:
    trimmed = list(records)[-BATCH_HISTORY_LIMIT:]
    payload = {
        "schema_version": BATCH_HISTORY_SCHEMA,
        "records": trimmed,
    }
    BATCH_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(
        BATCH_HISTORY_PATH,
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
    )


def _batch_history_payload() -> dict[str, object]:
    return {
        "schema_version": BATCH_HISTORY_SCHEMA,
        "path": _redact_history_path(BATCH_HISTORY_PATH),
        "records": _load_batch_history(),
    }


def _append_batch_history(record: dict) -> tuple[bool, str | None]:
    try:
        with _batch_history_lock():
            records, status = _read_batch_history_unlocked()
            if status == "unsupported":
                return False, "batch history schema is newer than supported"
            if status == "unreadable":
                return False, "batch history couldn't be read, so it was left as it is"
            if status == "corrupt" and BATCH_HISTORY_PATH.is_file():
                backup = _quarantine_persisted_state(BATCH_HISTORY_PATH, "batch history")
                if BATCH_HISTORY_PATH.exists():
                    return False, "could not quarantine corrupt batch history"
                if backup is None:
                    return False, "could not quarantine corrupt batch history"
            records.append(record)
            _write_batch_history(records)
        return True, None
    except OSError as e:
        _diag_log(f"batch history write failed: {e}", level="WARNING")
        return False, str(e)


def _update_batch_history_artifact(record_id: str | None, artifact: str, path: str | Path) -> bool:
    if not record_id or artifact not in {"report", "support_bundle"}:
        return False
    try:
        with _batch_history_lock():
            records, status = _read_batch_history_unlocked()
            if status in {"unsupported", "corrupt", "unreadable"}:
                _diag_log(f"batch history artifact update skipped: history is {status}", level="WARNING")
                return False
            for record in reversed(records):
                if record.get("id") == record_id:
                    record.setdefault("artifacts", {})[artifact] = _redact_history_path(path)
                    from datetime import datetime, timezone
                    record["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    _write_batch_history(records)
                    return True
    except OSError as e:
        _diag_log(f"batch history artifact update failed: {e}", level="WARNING")
    return False


def _metadata_mode_from_flags(strip_all: bool, strip_gps: bool = False, strip_device: bool = False) -> str:
    if strip_all:
        return "strip_all"
    if strip_gps and strip_device:
        return "strip_gps_device"
    if strip_gps:
        return "strip_gps"
    if strip_device:
        return "strip_device"
    return "preserve"


def _clean_history_options(options: dict) -> dict:
    cleaned: dict[str, object] = {}
    for key, value in options.items():
        if value in (None, "", [], {}):
            continue
        if isinstance(value, Path):
            cleaned[key] = _redact_history_path(value)
        elif isinstance(value, dict):
            nested = _clean_history_options(value)
            if nested:
                cleaned[key] = nested
        elif isinstance(value, (list, tuple, set)):
            cleaned[key] = [
                _redact_text(str(v)) if isinstance(v, str) else v
                for v in value
                if v not in (None, "")
            ]
        elif isinstance(value, str):
            cleaned[key] = _redact_text(value)[:500]
        else:
            cleaned[key] = value
    return cleaned


def _build_batch_history_record(
    *,
    surface: str,
    results: list[ConvertResult],
    options: dict,
    preset_name: str | None = None,
    wall_seconds: float | None = None,
    report_path: str | Path | None = None,
    support_bundle_path: str | Path | None = None,
) -> dict:
    from datetime import datetime, timezone
    import uuid

    converted = sum(1 for r in results if r.success)
    skipped = sum(1 for r in results if r.skipped)
    failed = sum(1 for r in results if not r.success and not r.skipped)
    bytes_before = sum(max(0, int(r.size_before or 0)) for r in results)
    bytes_after = sum(max(0, int(r.size_after or 0)) for r in results if r.success)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "id": f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}",
        "timestamp": timestamp,
        "app_version": APP_VERSION,
        "surface": surface,
        "preset": preset_name or "Manual",
        "options": _clean_history_options(options),
        "counts": {
            "total": len(results),
            "converted": converted,
            "skipped": skipped,
            "failed": failed,
            "failure_count": failed,
        },
        "bytes": {
            "before": bytes_before,
            "after": bytes_after,
            "delta": bytes_before - bytes_after,
        },
        "timing": {
            "wall_seconds": round(float(wall_seconds or 0.0), 3),
        },
        "artifacts": {
            "report": _redact_history_path(report_path),
            "support_bundle": _redact_history_path(support_bundle_path),
        },
        "privacy": {
            "source_images_stored": False,
            "source_paths_stored": False,
            "full_private_paths_stored": False,
        },
    }


def _cli_history_options(args, resize_mode: str, resize_value: int) -> dict:
    resize = f"{resize_mode}:{resize_value}" if resize_mode != "none" else None
    icc = getattr(args, "icc", None)
    if icc and str(icc).lower() != "srgb":
        icc = "custom"
    return {
        "format": args.format,
        "quality": int(args.quality),
        "workers": int(args.workers),
        "recursive": bool(args.recursive),
        "preserve_structure": not bool(args.no_structure),
        "in_place": bool(args.in_place),
        "skip_existing": bool(args.skip_existing),
        "metadata_mode": _metadata_mode_from_flags(
            bool(args.strip_metadata),
            bool(getattr(args, "strip_gps", False)),
            bool(getattr(args, "strip_device", False)),
        ),
        "resize": resize,
        "frames": getattr(args, "frames", "first"),
        "backend": getattr(args, "backend", "pillow"),
        "max_pixels": int(getattr(args, "max_pixels", DEFAULT_MAX_PIXELS)),
        "max_decoded_bytes": _parse_size_spec(
            getattr(args, "max_decoded_bytes", "512MB") or ""
        ) or DEFAULT_MAX_DECODED_BYTES,
        "max_frames": int(getattr(args, "max_frames", DEFAULT_MAX_FRAMES)),
        "max_decode_seconds": float(
            getattr(args, "max_decode_seconds", DEFAULT_MAX_DECODE_SECONDS)
        ),
        "progressive": bool(args.progressive),
        "jpegli": bool(getattr(args, "jpegli", False)),
        "chroma_420": bool(args.chroma_420),
        "lossless": bool(args.lossless),
        "srgb": bool(args.srgb),
        "tiff_compression": args.tiff_compression,
        "png_level": int(args.png_level),
        "png_lossy": bool(getattr(args, "png_lossy", False)),
        "xmp_sidecar": bool(getattr(args, "xmp_sidecar", False)),
        "recompress": bool(getattr(args, "recompress", False)),
        "icc": icc,
        "watermark": bool(getattr(args, "watermark", None)),
        "canvas": getattr(args, "canvas", None),
        "dpi": getattr(args, "dpi", None),
        "target_kb": getattr(args, "target_kb", None),
        "target_psnr": getattr(args, "target_psnr", None),
        "target_ssimulacra2": getattr(args, "target_ssimulacra2", None),
        "only_if_smaller": getattr(args, "only_if_smaller", None),
        "use_cache": bool(getattr(args, "use_cache", False)),
        "resume": bool(getattr(args, "resume", False)),
        "sidecar_history": bool(getattr(args, "sidecar_history", False)),
        "verify_quality": bool(getattr(args, "verify_quality", False)),
        "when_done": getattr(args, "when_done", "nothing"),
        "prefix_set": bool(args.prefix),
        "suffix_set": bool(args.suffix),
        "template_set": bool(getattr(args, "template", None)),
    }


def _tail_text(path: Path, max_lines: int = 200, max_bytes: int = 128_000) -> str:
    """Read the tail of a UTF-8-ish text file without loading large logs."""
    try:
        with path.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - max_bytes), os.SEEK_SET)
            raw = fp.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-max_lines:])
    except OSError:
        return ""


def _module_version(module_name: str, package_name: str) -> tuple[bool, str | None]:
    try:
        if module_name == "PyQt6":
            from PyQt6.QtCore import PYQT_VERSION_STR
            return True, PYQT_VERSION_STR
        module = importlib.import_module(module_name)
        version = getattr(module, "__version__", None)
        if version:
            return True, str(version)
        try:
            from importlib.metadata import version as package_version
            return True, package_version(package_name)
        except Exception:
            return True, None
    except Exception:
        try:
            from importlib.metadata import version as package_version
            return False, package_version(package_name)
        except Exception:
            return False, None


def _dependency_versions() -> dict[str, dict[str, object]]:
    deps: dict[str, dict[str, object]] = {}
    for module_name, (package_name, floor) in DEP_FLOORS.items():
        available, version = _module_version(module_name, package_name)
        deps[package_name] = {
            "module": module_name,
            "available": available,
            "version": version,
            "minimum": floor,
            "required": module_name in REQUIRED_DEPS,
        }
    return deps


def _native_codec_versions() -> dict[str, dict[str, object]]:
    """Detect versions of bundled native codec libraries where possible.

    These are the C/C++ libraries that actually decode untrusted image data.
    Python package versions alone don't capture the native binary that shipped.
    """
    codecs: dict[str, dict[str, object]] = {}

    try:
        info = pillow_heif.libheif_info()
        codecs["libheif"] = {
            "version": info.get("libheif"),
            "decoders": sorted(info.get("decoders", {}).keys()) if isinstance(info.get("decoders"), dict) else [],
            "encoders": sorted(info.get("encoders", {}).keys()) if isinstance(info.get("encoders"), dict) else [],
        }
        for codec_name in ("libde265", "x265", "dav1d", "aom"):
            dec = info.get("decoders", {})
            enc = info.get("encoders", {})
            if codec_name in dec or codec_name in enc:
                codecs[codec_name] = {"available": True}
    except Exception:
        codecs["libheif"] = {"version": None, "error": "libheif_info() unavailable"}

    try:
        from PIL import __version__ as pil_ver
        codecs["pillow"] = {"version": pil_ver}
        features = {}
        try:
            from PIL import features as pil_features
            for feat in ("libjpeg", "libjpeg_turbo", "zlib", "libtiff",
                         "freetype2", "littlecms2", "webp", "webp_anim",
                         "webp_mux", "xcb", "avif"):
                ver = pil_features.version(feat)
                if ver:
                    features[feat] = ver
        except Exception:
            pass
        if features:
            codecs["pillow_native"] = features
    except Exception:
        pass

    if HAS_RAWPY:
        try:
            codecs["libraw"] = {"version": getattr(rawpy, "libraw_version", None) or getattr(rawpy, "__version__", None)}
        except Exception:
            codecs["libraw"] = {"version": None}

    if HAS_JXL:
        try:
            codecs["libjxl"] = {"version": getattr(pillow_jxl, "__version__", None)}
        except Exception:
            codecs["libjxl"] = {"version": None}

    if HAS_VIPS:
        try:
            codecs["libvips"] = {"version": pyvips.version(0) * 10000 + pyvips.version(1) * 100 + pyvips.version(2)}
        except Exception:
            try:
                codecs["libvips"] = {"version": str(getattr(pyvips, "__version__", None))}
            except Exception:
                codecs["libvips"] = {"version": None}

    return codecs


def _optional_tool_status() -> dict[str, dict[str, object]]:
    tools = ("exiftool", "ffprobe", "jpegoptim", "jpegtran", "pngquant",
             "butteraugli", "ffmpeg-quality-metrics", "c2patool")
    status: dict[str, dict[str, object]] = {}
    for tool in tools:
        path = shutil.which(tool)
        status[tool] = {
            "available": path is not None,
            "path": _redact_text(path) if path else None,
        }
    status["c2pa-python"] = {
        "available": HAS_C2PA_PYTHON,
        "version": getattr(_c2pa_mod, "__version__", None) if HAS_C2PA_PYTHON else None,
    }
    return status


def _format_support_payload() -> list[dict[str, object]]:
    return [
        {
            "name": name,
            "available": bool(available),
            "extensions": sorted(exts),
        }
        for name, (exts, available) in sorted(get_format_families().items())
    ]


def build_format_capability_matrix() -> list[dict[str, object]]:
    """Full input/output capability matrix with dependency and metadata info."""
    output_fmts = {"JPEG", "PNG", "WebP", "TIFF"}
    if HAS_AVIF:
        output_fmts.add("AVIF")
    if HAS_JXL:
        output_fmts.add("JPEG XL")

    matrix = []
    for name, (exts, available) in sorted(get_format_families().items()):
        entry: dict[str, object] = {
            "family": name,
            "extensions": sorted(exts),
            "input": available,
            "output": name in output_fmts,
            "support": "built-in" if available else "unavailable",
            "metadata": "full",
            "install_hint": None,
        }
        if name == "Camera RAW":
            entry["support"] = "optional" if available else "unavailable"
            entry["install_hint"] = "pip install rawpy" if not available else None
            entry["metadata"] = "none (rawpy demosaics, no EXIF passthrough)"
        elif name == "JPEG XL":
            entry["support"] = "optional" if available else "unavailable"
            entry["install_hint"] = "pip install pillow-jxl-plugin" if not available else None
        elif name == "QOI":
            entry["metadata"] = "none (format does not support metadata)"
        elif name in ("BMP", "ICO/CUR"):
            entry["metadata"] = "limited (no EXIF/XMP)"
        elif name == "GIF":
            entry["metadata"] = "limited (comment and XMP only)"
        elif name == "JPEG 2000":
            entry["output"] = _htj2k_codec() is not None
            entry["metadata"] = ("limited (ICC only, no EXIF via Pillow); "
                                 "HTJ2K output (.j2c) is a bare codestream and keeps none")
            if not entry["output"]:
                entry["install_hint"] = "pip install imagecodecs (for HTJ2K output)"
        elif name == "AVIF":
            entry["output"] = HAS_AVIF
            if not HAS_AVIF:
                entry["install_hint"] = "pip install Pillow>=11.3 (native AVIF)"
        if name == "Plugins" and available:
            entry["support"] = "plugin"
            entry["metadata"] = "varies by plugin"
        matrix.append(entry)

    matrix.append({
        "family": "ExifTool",
        "extensions": [],
        "input": False,
        "output": False,
        "support": "available" if HAS_EXIFTOOL else "unavailable",
        "metadata": "full tag-copy (MakerNotes, GPS sub-IFDs, IPTC, XMP)",
        "install_hint": "https://exiftool.org/" if not HAS_EXIFTOOL else None,
    })
    return matrix


def _plugin_trust_payload() -> list[dict[str, object]]:
    rows = []
    for row in get_plugin_trust_rows():
        safe = dict(row)
        if "path" in safe:
            safe["path"] = _redact_text(str(safe["path"]))
        rows.append(safe)
    return rows


def _build_support_bundle_payload(settings_snapshot: dict | None = None) -> dict:
    from datetime import datetime, timezone

    native_codecs = _native_codec_versions()
    backend_report = build_backend_info()
    return {
        "schema_version": SUPPORT_BUNDLE_SCHEMA,
        "evidence_schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
        "app": {
            "name": "ImgConverter",
            "version": APP_VERSION,
            "frozen": _is_frozen(),
        },
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "privacy": {
            "redacted": True,
            "source_images_included": False,
            "notes": [
                "Local user paths are redacted.",
                "No source images or converted outputs are included.",
                "Recent logs may include redacted filenames from prior app activity.",
            ],
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "python": sys.version,
            "python_executable": _redact_text(sys.executable),
            "gil": _gil_status(),
        },
        "paths": {
            "config_dir": _redact_text(str(USER_CONFIG_DIR)),
            "cache_dir": _redact_text(str(USER_CACHE_DIR)),
            "log_path": _redact_text(str(USER_LOG_PATH)),
        },
        "schemas": {
            name: contract["schema_version"]
            for name, contract in PERSISTED_STATE_SCHEMAS.items()
        },
        "schema_policies": PERSISTED_STATE_SCHEMAS,
        "dependencies": _dependency_versions(),
        "native_codecs": native_codecs,
        "optional_tools": _optional_tool_status(),
        "backends": backend_report,
        "performance": {
            "schema_version": PERFORMANCE_EVIDENCE_SCHEMA,
            "native_codecs": native_codecs,
            "memory": _empty_memory_sample(),
            "benchmarks": backend_report.get("benchmark"),
        },
        "formats": _format_support_payload(),
        "format_capability_matrix": build_format_capability_matrix(),
        "plugins": {
            "contract": {
                "api_version": PLUGIN_API_VERSION,
                "capability_schema": PLUGIN_CAPABILITY_SCHEMA,
                "trust_schema": PLUGIN_TRUST_SCHEMA,
                "network_policy": "storage plugins must declare network=true for remote schemes",
            },
            "trust_rows": _plugin_trust_payload(),
            "loaded_capabilities": PLUGIN_CAPABILITIES,
        },
        "settings": settings_snapshot or {},
    }


def export_support_bundle(
    path: Path,
    *,
    settings_snapshot: dict | None = None,
    recent_log: str | None = None,
) -> Path:
    """Write a redacted diagnostic zip for support without source images."""
    bundle_path = Path(path).expanduser()
    if bundle_path.exists() and bundle_path.is_dir():
        raise OSError(f"support bundle path is a directory: {bundle_path}")
    bundle_path.parent.mkdir(parents=True, exist_ok=True)

    payload = _build_support_bundle_payload(settings_snapshot=settings_snapshot)
    disk_log = _redact_traceback(_tail_text(USER_LOG_PATH))
    gui_log = _redact_traceback(recent_log) if recent_log else ""

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{bundle_path.name}.",
        suffix=".tmp",
        dir=str(bundle_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("support.json", json.dumps(payload, indent=2, sort_keys=True))
            zf.writestr("recent-log.txt", disk_log)
            if gui_log:
                zf.writestr("gui-log.txt", gui_log)
            for crash in sorted(_crash_dir().glob("crash-*.txt")):
                zf.writestr(f"crashes/{crash.name}", _redact_text(_tail_text(crash)))
        os.replace(tmp_path, bundle_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return bundle_path


_check_for_update = _update.newer_release


class _UpdateCheckWorker(QThread):
    """Run the optional release check without outliving the main window."""

    result = pyqtSignal(str)

    def run(self):
        if self.isInterruptionRequested():
            return
        tag = _check_for_update(APP_VERSION)
        if tag and not self.isInterruptionRequested():
            self.result.emit(tag)


class _PluginTrustWorker(QThread):
    """Build the plugin trust inventory without blocking the dialog thread."""

    rows_ready = pyqtSignal(list)
    failed = pyqtSignal(str)

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            rows = get_plugin_trust_rows()
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))
            return
        if not self.isInterruptionRequested():
            self.rows_ready.emit(rows)




def _seed_user_preset_dir():
    """Dump built-in presets to disk on first launch so users can edit them."""
    try:
        USER_PRESET_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for name, payload in PRESETS.items():
        slug = name.lower().replace(" ", "-").replace("/", "-")
        target = USER_PRESET_DIR / f"{slug}.json"
        if not target.exists():
            try:
                _write_text_atomic(target, json.dumps({"name": name, **payload}, indent=2) + "\n")
            except OSError as e:
                _diag_log(f"preset seed failed for {target}: {e}", level="WARNING")


def list_presets() -> dict[str, dict]:
    """Return a merged dict of built-in + user-supplied presets (user wins)."""
    merged = {k: dict(v) for k, v in PRESETS.items()}
    if USER_PRESET_DIR.is_dir():
        for path in sorted(USER_PRESET_DIR.glob("*.json")):
            data, status, _schema = _read_persisted_json(
                path,
                "preset",
                PRESET_SCHEMA_VERSION,
            )
            if status in {"missing", "unsupported", "corrupt", "unreadable"} or not isinstance(data, dict):
                continue
            display = data.get("name") or path.stem
            payload = {k: v for k, v in data.items() if k != "name"}
            if status == "legacy":
                migrated = normalize_preset(payload)
                migrated["schema_version"] = PRESET_SCHEMA_VERSION
                if display:
                    migrated["name"] = str(display)
                try:
                    _write_text_atomic(
                        path,
                        json.dumps(migrated, indent=2, sort_keys=True, default=str) + "\n",
                    )
                    payload = {k: v for k, v in migrated.items() if k != "name"}
                except OSError:
                    _diag_log("preset migration write failed", level="WARNING")
            merged[str(display)] = payload
    return merged


def export_preset_bundle(name: str, path: Path) -> bool:
    """Export a preset as a shareable JSON bundle with metadata."""
    preset = load_preset(name)
    if preset is None:
        return False
    normalized = normalize_preset(preset)
    cli_parts = ["imgconverter"]
    fmt_map = {0: "auto", 1: "jpeg", 2: "png", 3: "webp", 4: "avif", 5: "tiff", 6: "jxl"}
    fmt_val = normalized.get("format") or normalized.get("fmt", "auto")
    if isinstance(fmt_val, int):
        fmt_val = fmt_map.get(fmt_val, "auto")
    if fmt_val != "auto":
        cli_parts.append(f"--format {fmt_val}")
    quality = normalized.get("quality", 92)
    if quality != 92:
        cli_parts.append(f"--quality {quality}")
    if normalized.get("progressive"):
        cli_parts.append("--progressive")
    if normalized.get("jpegli"):
        cli_parts.append("--jpegli")
    if normalized.get("srgb") or normalized.get("convert_to_srgb"):
        cli_parts.append("--srgb")

    bundle = {
        "imgconverter_preset_bundle": True,
        "schema_version": PRESET_SCHEMA_VERSION,
        "name": name,
        "app_version": APP_VERSION,
        "cli_equivalent": " ".join(cli_parts) + " --input <dir>",
        "preset": normalized,
    }
    _write_text_atomic(path, json.dumps(bundle, indent=2, default=str) + "\n")
    return True


def import_preset_bundle(path: Path) -> tuple[bool, str]:
    """Import a preset bundle JSON file into the user preset directory."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return False, f"failed to read bundle: {e}"
    if not isinstance(data, dict) or not data.get("imgconverter_preset_bundle"):
        return False, "not a valid ImgConverter preset bundle"
    raw_schema = data.get("schema_version", 0)
    if isinstance(raw_schema, bool):
        return False, "bundle has an invalid schema version"
    try:
        sv = int(raw_schema)
    except (TypeError, ValueError, OverflowError):
        return False, "bundle has an invalid schema version"
    if sv < 0:
        return False, "bundle has an invalid schema version"
    if sv > PRESET_SCHEMA_VERSION:
        return False, f"bundle schema version {sv} is newer than supported ({PRESET_SCHEMA_VERSION})"
    name = data.get("name", Path(path).stem)
    preset = data.get("preset", {})
    if not isinstance(preset, dict) or not preset:
        return False, "bundle contains no preset data"
    preset = normalize_preset(preset)
    preset["name"] = str(name)
    preset["schema_version"] = PRESET_SCHEMA_VERSION
    # A shared preset doesn't get to replace someone's originals by itself.
    note = ""
    if preset.pop("in_place", False):
        note = ". It was made for in-place mode, which stays off until you turn it on"
    # Only letters, digits, dots and dashes, so the file can't land anywhere else.
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(name).lower()).strip("-.") or "preset"
    folder = USER_PRESET_DIR.resolve()
    target = folder / f"{slug}.json"
    if target.resolve().parent != folder:
        return False, f"the preset name {str(name)!r} can't be used as a file name"
    folder.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(target, json.dumps(preset, indent=2, default=str) + "\n")
    return True, f"imported preset '{name}' to {target}{note}"


def load_preset(name: str) -> dict | None:
    """Resolve ``name`` against built-ins + user dir; return preset dict or None."""
    presets = list_presets()
    # Exact match first, then case-insensitive, then slug match.
    if name in presets:
        return presets[name]
    lc = name.lower()
    for k, v in presets.items():
        if k.lower() == lc:
            return v
    slug_target = name.lower().replace("-", " ")
    for k, v in presets.items():
        if k.lower() == slug_target:
            return v
    return None


PRESETS = {
    "Web Optimized": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "fmt": 1,              # JPEG
        "quality": 80,
        "progressive_jpeg": True,
        "chroma_subsampling": True,
        "convert_to_srgb": True,
        "resize_enabled": True,
        "resize_mode": 0,      # Max Dimension
        "resize_value": 1920,
    },
    "Archive Quality": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "fmt": 2,              # PNG
        "quality": 92,
        "png_compress_level": 6,
        "resize_enabled": False,
    },
    "Mobile Friendly": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "fmt": 3,              # WebP
        "quality": 75,
        "convert_to_srgb": True,
        "resize_enabled": True,
        "resize_mode": 0,      # Max Dimension
        "resize_value": 1080,
    },
    "Print / TIFF": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "fmt": 5,              # TIFF
        "tiff_compression": 1, # LZW
        "resize_enabled": False,
    },
}


def _apply_preset_to_gui_controls(window, preset: dict):
    """Apply a normalized or legacy preset to MainWindow-like controls."""
    norm = normalize_preset(preset)
    if "format" in norm:
        fmt_values = getattr(window, "_fmt_values", list(FORMAT_CHOICES))
        if norm["format"] in fmt_values:
            window.fmt_combo.setCurrentIndex(fmt_values.index(norm["format"]))
    if "quality" in norm:
        window.quality_slider.setValue(norm["quality"])
    if "workers" in norm:
        window.workers_spin.setValue(norm["workers"])
    for key, attr in (
        ("progressive", "progressive_jpeg_chk"),
        ("jpegli", "jpegli_chk"),
        ("lossless", "lossless_webp_chk"),
        ("chroma_420", "chroma_chk"),
        ("srgb", "srgb_chk"),
        ("in_place", "inplace_chk"),
        ("skip_existing", "skip_existing_chk"),
        ("xmp_sidecar", "xmp_sidecar_chk"),
        ("recompress", "recompress_chk"),
        ("png_lossy", "png_lossy_chk"),
    ):
        if key in norm:
            getattr(window, attr).setChecked(norm[key])
    if "no_keep_dates" in norm:
        window.keep_dates_chk.setChecked(not norm["no_keep_dates"])
    if "strip_metadata" in norm:
        if norm["strip_metadata"]:
            window.meta_combo.setCurrentIndex(3)
        else:
            window.meta_combo.setCurrentIndex(0)
    if norm.get("strip_gps") and not norm.get("strip_metadata"):
        if norm.get("strip_device"):
            window.meta_combo.setCurrentIndex(2)
        else:
            window.meta_combo.setCurrentIndex(1)
    if "no_structure" in norm:
        window.structure_chk.setChecked(not norm["no_structure"])
    if "recursive" in norm:
        window.recursive_chk.setChecked(norm["recursive"])
    if "resize_enabled" in norm:
        window.resize_chk.setChecked(norm["resize_enabled"])
        if norm["resize_enabled"]:
            if "resize_mode_index" in norm:
                window.resize_combo.setCurrentIndex(norm["resize_mode_index"])
            if "resize_value" in norm:
                window.resize_spin.setValue(norm["resize_value"])
    if "tiff_compression" in norm:
        window.tiff_comp_combo.setCurrentIndex(_choice_index(norm["tiff_compression"], TIFF_COMPRESSION_CHOICES))
    if "png_level" in norm:
        window.png_level_spin.setValue(norm["png_level"])
    for key, attr in (
        ("prefix", "prefix_edit"),
        ("suffix", "suffix_edit"),
        ("template", "template_edit"),
        ("icc", "icc_edit"),
        ("watermark", "watermark_edit"),
        ("canvas", "canvas_edit"),
        ("canvas_bg", "canvas_bg_edit"),
        ("background", "background_edit"),
        ("max_file_size", "max_file_size_edit"),
        ("max_decoded_bytes", "max_decoded_bytes_edit"),
    ):
        if key in norm:
            value = norm[key]
            getattr(window, attr).setText(str(value) if key == "max_decoded_bytes" else value)
    if "exclude" in norm:
        window.exclude_edit.setText("; ".join(norm["exclude"]))
    if "dpi" in norm:
        window.dpi_spin.setValue(norm["dpi"])
    if "avif_speed" in norm:
        window.avif_speed_spin.setValue(norm["avif_speed"])
    for key, attr in (
        ("max_pixels", "max_pixels_spin"),
        ("max_frames", "max_frames_spin"),
        ("max_decode_seconds", "max_decode_seconds_spin"),
    ):
        if key in norm and hasattr(window, attr):
            getattr(window, attr).setValue(norm[key])
    if "avif_codec" in norm:
        codec = norm["avif_codec"]
        if codec != "auto" and codec not in _avif_encoders():
            if log := getattr(window, "_log", None):
                log(f"Preset: AVIF codec {codec} isn't in this Pillow build, so Auto is used.")
            codec = "auto"
        window.avif_codec_combo.setCurrentIndex(_choice_index(codec, AVIF_CODEC_CHOICES))
    if "frames" in norm:
        window.frames_combo.setCurrentIndex(_choice_index(norm["frames"], FRAMES_CHOICES))
    if "tone_map" in norm:
        window.tone_map_combo.setCurrentIndex(_choice_index(norm["tone_map"], TONE_MAP_CHOICES))
    if "only_if_smaller" in norm:
        window.only_if_smaller_chk.setChecked(True)
        window.only_if_smaller_spin.setValue(int(norm["only_if_smaller"]))
    if "target_kb" in norm:
        window.target_kb_spin.setValue(int(norm["target_kb"]))
    if "target_psnr" in norm:
        window.target_psnr_spin.setValue(norm["target_psnr"])
    if "target_ssimulacra2" in norm:
        window.target_ssim2_spin.setValue(norm["target_ssimulacra2"])
    if "verify_quality" in norm:
        window.verify_quality_chk.setChecked(norm["verify_quality"])
    for key, attr in (
        ("brightness", "brightness_spin"),
        ("contrast", "contrast_spin"),
        ("saturation", "saturation_spin"),
        ("sharpness", "sharpness_spin"),
        ("blur", "blur_spin"),
        ("hue", "hue_spin"),
        ("vignette", "vignette_spin"),
        ("grain", "grain_spin"),
        ("border_width", "border_width_spin"),
    ):
        if key in norm and hasattr(window, attr):
            getattr(window, attr).setValue(norm[key])
    for key, attr in (
        ("grayscale", "grayscale_chk"),
        ("sepia", "sepia_chk"),
        ("invert", "invert_chk"),
    ):
        if key in norm and hasattr(window, attr):
            getattr(window, attr).setChecked(norm[key])
    for key, attr in (
        ("tint", "tint_edit"),
        ("border_color", "border_color_edit"),
    ):
        if key in norm and hasattr(window, attr):
            getattr(window, attr).setText(norm[key])
    for key, attr in (
        ("adjust_preset", "edit_preset_combo"),
        ("social", "social_combo"),
    ):
        value = norm.get(key)
        if value and hasattr(window, attr):
            combo = getattr(window, attr)
            index = combo.findData(value)
            if index >= 0:
                combo.setCurrentIndex(index)


# ── Disk Space Estimation ─────────────────────────────────────────────────────

SIZE_ESTIMATE_FACTORS = {"jpeg": 0.8, "auto": 0.8, "png": 1.2, "webp": 0.7, "avif": 0.5, "tiff": 1.5, "jxl": 0.45,
                         "htj2k": 0.8}


def _estimate_output_size(total_input_bytes: int, fmt: str) -> int:
    """Estimate total output size based on format and input size."""
    factor = SIZE_ESTIMATE_FACTORS.get(fmt, 1.0)
    return int(total_input_bytes * factor)


def _configure_inventory_table(table: QTableWidget):
    """Apply consistent, keyboard-friendly table behavior for management dialogs."""
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.horizontalHeader().setHighlightSections(False)
    table.horizontalHeader().setMinimumSectionSize(90)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)


def _app_settings():
    # The release gate opens the packaged app with settings of its own.
    if path := os.environ.get("IMGCONVERTER_SETTINGS"):
        return QSettings(path, QSettings.Format.IniFormat)
    return QSettings("ImgConverter", "ImgConverter")


def _restore_dialog_geometry(dialog: QDialog, default_w: int, default_h: int):
    settings = _app_settings()
    key = f"dialog_geometry/{dialog.__class__.__name__}"
    geom = settings.value(key)
    if geom:
        dialog.restoreGeometry(geom)
    else:
        dialog.resize(default_w, default_h)
    def _on_close():
        s = _app_settings()
        s.setValue(f"dialog_geometry/{dialog.__class__.__name__}", dialog.saveGeometry())
    dialog.finished.connect(_on_close)


def _add_dialog_header(layout: QVBoxLayout, eyebrow: str, title: str, description: str):
    """Add the shared visible hierarchy used by every secondary surface."""
    frame = QFrame()
    frame.setObjectName("dialogHeader")
    frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
    header_layout = QVBoxLayout(frame)
    header_layout.setContentsMargins(12, 10, 12, 10)
    header_layout.setSpacing(2)

    eyebrow_label = QLabel(eyebrow.upper())
    eyebrow_label.setObjectName("dialogEyebrow")
    eyebrow_label.setAccessibleName(
        QApplication.translate("ImgConverter", "{} category").format(title)
    )
    title_label = QLabel(title)
    title_label.setObjectName("dialogTitle")
    description_label = QLabel(description)
    description_label.setObjectName("dialogDescription")
    description_label.setWordWrap(True)

    header_layout.addWidget(eyebrow_label)
    header_layout.addWidget(title_label)
    header_layout.addWidget(description_label)
    layout.addWidget(frame)


def _set_dialog_status(label: QLabel, message: str, tone: str = "ready"):
    """Update inline dialog feedback with semantic text and visual tone."""
    label.setText(message)
    label.setProperty("tone", tone)
    label.setAccessibleDescription(message)
    label.setStatusTip(message)
    label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
    _refresh_widget_style(label)


def _exec_dialog_and_delete(dialog: QDialog) -> int:
    """Run a modal dialog and release its Qt object after the nested loop."""
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()


class PluginTrustDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Plugin Trust"))
        _restore_dialog_geometry(self, 880, 460)
        self._rows: list[dict] = []
        self._refresh_worker: _PluginTrustWorker | None = None
        self._refresh_announcement: str | None = None
        self._refresh_tone: str | None = None
        self._deferred_close = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        _add_dialog_header(
            layout,
            self.tr("Extensions"),
            self.tr("Plugin trust"),
            self.tr("Review locally installed plugins before allowing their code to run."),
        )

        self.status_label = QLabel(self.tr("Loading plugin trust inventory..."))
        self.status_label.setObjectName("dialogStatus")
        self.status_label.setProperty("tone", "active")
        self.status_label.setAccessibleName(self.tr("Plugin trust summary"))
        layout.addWidget(self.status_label)

        self.empty_label = QLabel(self.tr(
            "No plugins found. Add a plugin under ~/.imgconverter/plugins or install a package "
            "that exposes an ImgConverter plugin entry point, then refresh."
        ))
        self.empty_label.setObjectName("emptyState")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels([
            self.tr("Plugin"), self.tr("Path"), self.tr("Status"), self.tr("Hash (first 12)"),
            self.tr("Reason"), self.tr("Contract"),
        ])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAccessibleName(self.tr("Plugin trust inventory"))
        self.table.setAccessibleDescription(self.tr(
            "Installed plugin files with trust, API, capability, and network declarations; "
            "the full SHA-256 is available on hover"
        ))
        _configure_inventory_table(self.table)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.refresh_btn = QPushButton(self.tr("Refresh"))
        self.trust_btn = QPushButton(self.tr("Trust Selected"))
        self.untrust_btn = QPushButton(self.tr("Remove Trust"))
        self.close_btn = QPushButton(self.tr("Close"))
        self.trust_btn.setObjectName("primaryBtn")
        self.untrust_btn.setObjectName("dangerBtn")
        self.close_btn.setObjectName("secondaryBtn")
        self.refresh_btn.setIcon(_create_line_icon("refresh"))
        self.trust_btn.setIcon(_create_line_icon("check", CAT["crust"]))
        self.untrust_btn.setIcon(_create_line_icon("trash", CAT["red"]))
        buttons.addWidget(self.refresh_btn)
        buttons.addStretch()
        buttons.addWidget(self.trust_btn)
        buttons.addWidget(self.untrust_btn)
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

        self.refresh_btn.clicked.connect(self._refresh)
        self.trust_btn.clicked.connect(self._trust_selected)
        self.untrust_btn.clicked.connect(self._untrust_selected)
        self.close_btn.clicked.connect(self.accept)
        for button, name, desc in (
            (self.refresh_btn, self.tr("Refresh plugin trust inventory"), self.tr("Reload plugin trust status from disk")),
            (self.trust_btn, self.tr("Trust selected plugin"), self.tr("Record the selected plugin file hash as trusted")),
            (self.untrust_btn, self.tr("Untrust selected plugin"), self.tr("Remove the selected plugin from the local trust manifest")),
            (self.close_btn, self.tr("Close plugin trust"), self.tr("Close the plugin trust dialog")),
        ):
            button.setAccessibleName(name)
            button.setAccessibleDescription(desc)
            button.setStatusTip(desc)
        self._refresh()
        self._update_actions()

    def _set_refresh_busy(self, busy: bool):
        self.refresh_btn.setEnabled(not busy)
        if busy:
            self.trust_btn.setEnabled(False)
            self.untrust_btn.setEnabled(False)
        else:
            self._update_actions()

    def _refresh(self, announcement: str | None = None, tone: str | None = None):
        worker = self._refresh_worker
        if worker is not None and worker.isRunning():
            return
        self._refresh_announcement = announcement
        self._refresh_tone = tone
        self._set_refresh_busy(True)
        _set_dialog_status(
            self.status_label,
            self.tr("Loading plugin trust inventory..."),
            "active",
        )
        worker = _PluginTrustWorker(self)
        self._refresh_worker = worker
        worker.rows_ready.connect(self._on_refresh_rows)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_refresh_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_refresh_rows(self, rows: list):
        self._apply_rows(
            rows,
            self._refresh_announcement,
            self._refresh_tone,
        )

    def _on_refresh_failed(self, error: str):
        self._apply_rows(
            [],
            self.tr("Could not load plugin trust inventory: {}.").format(error),
            "danger",
        )

    def _on_refresh_worker_finished(self):
        worker = self.sender()
        if worker is self._refresh_worker:
            self._refresh_worker = None
        if self._deferred_close:
            self._deferred_close = False
            self.close()

    def _apply_rows(
        self,
        rows: list[dict],
        announcement: str | None = None,
        tone: str | None = None,
    ):
        self._rows = list(rows)
        self.table.setRowCount(len(self._rows))
        for row_idx, row in enumerate(self._rows):
            capabilities = row.get("capabilities")
            if isinstance(capabilities, dict):
                hook_parts = []
                for key in ("decoders", "encoders", "storage"):
                    values = capabilities.get(key) or []
                    if values:
                        hook_parts.append(f"{key}={','.join(map(str, values))}")
                network = capabilities.get("network")
                hook_parts.append(f"network={'on' if network is True else 'off' if network is False else '?'}")
                contract = (
                    f"API {row.get('api_version') or '?'} / schema "
                    f"{row.get('capability_schema') or '?'}; "
                    f"{'; '.join(hook_parts) if hook_parts else 'no hooks'}"
                )
            else:
                contract = "unavailable"
            values = {
                "name": row.get("name", ""),
                "path": row.get("path", ""),
                "status": row.get("status", ""),
                "hash_prefix": row.get("hash_prefix", ""),
                "reason": row.get("reason", ""),
                "contract": contract,
            }
            for col_idx, key in enumerate(("name", "path", "status", "hash_prefix", "reason", "contract")):
                item = QTableWidgetItem(str(values[key]))
                if key == "hash_prefix":
                    item.setToolTip(str(row.get("sha256") or row.get(key, "")))
                elif key == "contract":
                    item.setToolTip(str(capabilities or row.get("contract_status", "")))
                else:
                    item.setToolTip(str(row.get(key, "")))
                self.table.setItem(row_idx, col_idx, item)
        self.table.resizeColumnsToContents()
        total = len(self._rows)
        needs_review = sum(1 for r in self._rows if r.get("status") in {"untrusted", "changed"})
        if total == 0:
            text = self.tr("No plugins are currently available for review.")
            summary_tone = "ready"
        elif needs_review:
            review_phrase = self.tr("needs review") if needs_review == 1 else self.tr("need review")
            template = self.tr(
                "{} plugin entry found; {} {}."
                if total == 1
                else "{} plugin entries found; {} {}."
            )
            text = template.format(total, needs_review, review_phrase)
            summary_tone = "warning"
        else:
            template = self.tr(
                "{} plugin entry found; all trust decisions are current."
                if total == 1
                else "{} plugin entries found; all trust decisions are current."
            )
            text = template.format(total)
            summary_tone = "success"
        _set_dialog_status(self.status_label, announcement or text, tone or summary_tone)
        self.empty_label.setVisible(total == 0)
        self.table.setVisible(total > 0)
        self._refresh_announcement = None
        self._refresh_tone = None
        self._set_refresh_busy(False)

    def closeEvent(self, event):
        worker = self._refresh_worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(3000):
                self._deferred_close = True
                self.hide()
                event.ignore()
                return
        super().closeEvent(event)

    def _selected_row(self) -> dict | None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._rows):
            return None
        return self._rows[row]

    def _update_actions(self):
        row = self._selected_row()
        status = row.get("status") if row else None
        self.trust_btn.setEnabled(status in {"untrusted", "changed"})
        self.untrust_btn.setEnabled(status in {"trusted", "changed", "missing"})
        self.trust_btn.setToolTip(
            self.tr("Record the selected plugin's current hash as trusted")
            if self.trust_btn.isEnabled()
            else self.tr("Select an untrusted or changed plugin to enable this action")
        )
        self.untrust_btn.setToolTip(
            self.tr("Remove the selected plugin from the local trust manifest")
            if self.untrust_btn.isEnabled()
            else self.tr("Select a trusted plugin entry to enable this action")
        )

    def _trust_selected(self):
        row = self._selected_row()
        if not row or row.get("status") == "missing":
            _set_dialog_status(
                self.status_label,
                self.tr("Select an available untrusted or changed plugin first."),
                "warning",
            )
            return
        ok, msg = _trust_plugin(row.get("trust_ref") or row["path"])
        self._refresh(msg, "success" if ok else "danger")

    def _untrust_selected(self):
        row = self._selected_row()
        if not row:
            _set_dialog_status(
                self.status_label,
                self.tr("Select a trusted plugin entry first."),
                "warning",
            )
            return
        ok, msg = _untrust_plugin(row.get("trust_ref") or row["name"])
        self._refresh(msg, "success" if ok else "danger")


class BatchHistoryDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Batch History"))
        _restore_dialog_geometry(self, 920, 460)
        self._records: list[dict] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        _add_dialog_header(
            layout,
            self.tr("Activity"),
            self.tr("Batch history"),
            self.tr("Review private, redacted summaries of completed conversions stored on this device."),
        )

        self.status_label = QLabel(self.tr("Loading batch history..."))
        self.status_label.setObjectName("dialogStatus")
        self.status_label.setProperty("tone", "active")
        self.status_label.setAccessibleName(self.tr("Batch history summary"))
        layout.addWidget(self.status_label)

        self.empty_label = QLabel(self.tr(
            "No completed batches yet. Finish a conversion and its redacted summary will appear here."
        ))
        self.empty_label.setObjectName("emptyState")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            self.tr("Started"), self.tr("Surface"), self.tr("Preset"), self.tr("Options"), self.tr("Result"), self.tr("Bytes"), self.tr("Artifacts"),
        ])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAccessibleName(self.tr("Batch session history"))
        self.table.setAccessibleDescription(self.tr("Read-only completed batch summaries without source paths"))
        _configure_inventory_table(self.table)
        layout.addWidget(self.table)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.refresh_btn = QPushButton(self.tr("Refresh"))
        self.close_btn = QPushButton(self.tr("Close"))
        self.refresh_btn.setObjectName("secondaryBtn")
        self.close_btn.setObjectName("secondaryBtn")
        self.refresh_btn.setIcon(_create_line_icon("refresh"))
        buttons.addWidget(self.refresh_btn)
        buttons.addStretch()
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

        self.refresh_btn.clicked.connect(self._refresh)
        self.close_btn.clicked.connect(self.accept)
        for button, name, desc in (
            (self.refresh_btn, self.tr("Refresh batch history"), self.tr("Reload local batch history from disk")),
            (self.close_btn, self.tr("Close batch history"), self.tr("Close the batch history dialog")),
        ):
            button.setAccessibleName(name)
            button.setAccessibleDescription(desc)
            button.setStatusTip(desc)
        self._refresh()

    def _refresh(self):
        self._records = list(reversed(_load_batch_history()))
        self.table.setRowCount(len(self._records))
        for row_idx, record in enumerate(self._records):
            values = self._row_values(record)
            for col_idx, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row_idx, col_idx, item)
        self.table.resizeColumnsToContents()
        total = len(self._records)
        failed = 0
        for record in self._records:
            counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            failed_raw = counts.get("failed", counts.get("failure_count", 0))
            if _safe_history_int(failed_raw) > 0:
                failed += 1
        if total == 0:
            text = self.tr("No completed batches have been recorded on this device.")
            tone = "ready"
        elif failed:
            review_phrase = self.tr("needs review") if failed == 1 else self.tr("need review")
            text = self.tr(
                "{} completed batch; {} {}."
                if total == 1
                else "{} completed batches; {} {}."
            ).format(total, failed, review_phrase)
            tone = "warning"
        else:
            text = self.tr(
                "{} completed batch; no failures recorded."
                if total == 1
                else "{} completed batches; no failures recorded."
            ).format(total)
            tone = "success"
        _set_dialog_status(self.status_label, text, tone)
        self.empty_label.setVisible(total == 0)
        self.table.setVisible(total > 0)

    def _row_values(self, record: dict) -> list[str]:
        counts = record.get("counts", {}) if isinstance(record.get("counts"), dict) else {}
        byte_info = record.get("bytes", {}) if isinstance(record.get("bytes"), dict) else {}
        options = record.get("options", {}) if isinstance(record.get("options"), dict) else {}
        artifacts = record.get("artifacts", {}) if isinstance(record.get("artifacts"), dict) else {}
        fmt = str(options.get("format", "auto")).upper()
        option_bits = [
            self.tr("{} output").format(fmt),
            self.tr("Quality {}").format(options.get("quality", "—")),
            self.tr("{} workers").format(options.get("workers", "—")),
        ]
        if options.get("resize"):
            option_bits.append(self.tr("Resize {}").format(options.get("resize")))
        if options.get("metadata_mode") and options.get("metadata_mode") != "preserve":
            option_bits.append(str(options.get("metadata_mode")).replace("_", " ").title())
        result = (
            f"{_safe_history_int(counts.get('converted', 0))} converted, "
            f"{_safe_history_int(counts.get('skipped', 0))} skipped, "
            f"{_safe_history_int(counts.get('failed', counts.get('failure_count', 0)))} failed"
        )
        bytes_text = (
            f"{_fmt_size(_safe_history_int(byte_info.get('before', 0) or 0))} -> "
            f"{_fmt_size(_safe_history_int(byte_info.get('after', 0) or 0))}"
        )
        artifact_bits = []
        if artifacts.get("report"):
            artifact_bits.append(f"report: {artifacts['report']}")
        if artifacts.get("support_bundle"):
            artifact_bits.append(f"support: {artifacts['support_bundle']}")
        return [
            str(record.get("timestamp", "")),
            {"gui": self.tr("Desktop app"), "cli": self.tr("Command line")}.get(
                str(record.get("surface", "")).lower(), str(record.get("surface", ""))
            ),
            str(record.get("preset", "Manual")),
            " · ".join(option_bits),
            result,
            bytes_text,
            "; ".join(artifact_bits) if artifact_bits else self.tr("No exports"),
        ]


WATCH_PROFILES_FILE = USER_CONFIG_DIR / "watch-profiles.json"


def _watch_profile_path_key(path: str | Path) -> str:
    """Return a stable comparison key for a watch-profile directory."""
    raw = os.path.expanduser(str(path).strip())
    try:
        resolved = Path(raw).resolve(strict=False)
        return os.path.normcase(os.path.abspath(os.path.normpath(str(resolved))))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(os.path.normpath(raw)))


def _watch_profile_path_error(source: str, output: str) -> str | None:
    """Return an actionable error when a profile's folders overlap."""
    if not source or not output:
        return "Choose both a source folder and an output folder."
    source_key = _watch_profile_path_key(source)
    output_key = _watch_profile_path_key(output)
    if source_key == output_key:
        return "Choose a different output folder from the source folder."
    try:
        source_path = Path(source).expanduser().resolve(strict=False)
        output_path = Path(output).expanduser().resolve(strict=False)
        if output_path.is_relative_to(source_path):
            return "Choose an output folder outside the source folder."
    except (OSError, RuntimeError, ValueError):
        return "Choose valid source and output folders."
    return None


def _load_watch_profiles() -> list[dict]:
    data, status, _schema = _read_persisted_json(
        WATCH_PROFILES_FILE,
        "watch profiles",
        WATCH_PROFILES_SCHEMA,
        allow_legacy_list=True,
    )
    if status == "unsupported":
        # Shown read-only; _save_watch_profiles leaves the file alone.
        try:
            data = json.loads(WATCH_PROFILES_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        profiles = data.get("profiles") if isinstance(data, dict) else None
        return _loadable_watch_profiles(profiles) if isinstance(profiles, list) else []
    if status in {"missing", "corrupt", "unreadable"}:
        return []
    profiles = data.get("profiles", []) if isinstance(data, dict) else data
    if not isinstance(profiles, list):
        _quarantine_persisted_state(WATCH_PROFILES_FILE, "watch profiles")
        return []
    cleaned = _loadable_watch_profiles(profiles)
    if status == "legacy":
        try:
            _write_text_atomic(
                WATCH_PROFILES_FILE,
                json.dumps(
                    {"schema_version": WATCH_PROFILES_SCHEMA, "profiles": cleaned},
                    indent=2,
                    sort_keys=True,
                ) + "\n",
            )
        except OSError:
            _diag_log("watch profile migration write failed", level="WARNING")
    return cleaned


def _save_watch_profiles(profiles: list[dict]) -> bool:
    newer = _newer_state_on_disk(WATCH_PROFILES_FILE, WATCH_PROFILES_SCHEMA)
    if newer is not None:
        _diag_log(f"watch profiles were saved by a newer version (format {newer}); left unchanged",
                  level="WARNING")
        return False
    try:
        _write_text_atomic(
            WATCH_PROFILES_FILE,
            json.dumps(
                {
                    "schema_version": WATCH_PROFILES_SCHEMA,
                    "profiles": _loadable_watch_profiles(profiles),
                },
                indent=2,
                sort_keys=True,
            ) + "\n",
        )
    except OSError as e:
        _diag_log(f"watch profile save failed: {e}", level="WARNING")
        return False
    return True


def _loadable_watch_profiles(profiles: list[dict]) -> list[dict]:
    """Return sanitized on-demand profile records.

    Keep the legacy ``enabled`` field when reading and writing so older config
    files remain loadable, but the GUI intentionally does not present it as a
    live watcher switch.
    """
    cleaned = []
    for raw in profiles:
        if not isinstance(raw, dict):
            continue
        source = str(raw.get("source", "")).strip()
        if not source:
            continue
        output = str(raw.get("output", "")).strip() or str(Path(source) / "converted")
        cleaned.append({
            "source": source,
            "output": output,
            "preset": str(raw.get("preset", "Default") or "Default"),
            "enabled": _preset_bool(raw.get("enabled", True)),
            "last_run": raw.get("last_run") if isinstance(raw.get("last_run"), str) else None,
            "last_error": raw.get("last_error") if isinstance(raw.get("last_error"), str) else None,
            "last_count": max(0, _safe_history_int(raw.get("last_count", 0))),
        })
    return cleaned


class WatchFolderDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Watch Folder Profiles"))
        _restore_dialog_geometry(self, 860, 460)
        self._profiles: list[dict] = _load_watch_profiles()
        self._read_only = _newer_state_on_disk(WATCH_PROFILES_FILE, WATCH_PROFILES_SCHEMA) is not None
        self._run_now_worker: _RunNowWorker | None = None
        self._run_active = False
        self._run_now_cancelled = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        _add_dialog_header(
            layout,
            self.tr("Automation"),
            self.tr("Watch folder profiles"),
            self.tr("Save repeatable local folder-to-folder conversion workflows and run them on demand."),
        )

        self.status_label = QLabel(self.tr("Loading watch profiles..."))
        self.status_label.setObjectName("dialogStatus")
        self.status_label.setProperty("tone", "active")
        self.status_label.setAccessibleName(self.tr("Watch folder summary"))
        layout.addWidget(self.status_label)

        self.empty_label = QLabel(self.tr(
            "No watch profiles yet. Add one to pair a source folder, output folder, and conversion preset."
        ))
        self.empty_label.setObjectName("emptyState")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)

        self.run_progress = QProgressBar()
        self.run_progress.setAccessibleName(self.tr("Watch profile run progress"))
        self.run_progress.setFormat(self.tr("Preparing run..."))
        self.run_progress.setVisible(False)
        layout.addWidget(self.run_progress)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            self.tr("Source Folder"), self.tr("Output Folder"), self.tr("Preset"), self.tr("Mode"),
            self.tr("Last Run"), self.tr("Converted"), self.tr("Status"),
        ])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAccessibleName(self.tr("Watch folder profiles"))
        self.table.setAccessibleDescription(self.tr("Saved local folders available for on-demand conversion"))
        _configure_inventory_table(self.table)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.add_btn = QPushButton(self.tr("Add Profile"))
        self.remove_btn = QPushButton(self.tr("Remove"))
        self.run_now_btn = QPushButton(self.tr("Run Now"))
        self.close_btn = QPushButton(self.tr("Close"))
        self.add_btn.setObjectName("primaryBtn")
        self.remove_btn.setObjectName("dangerBtn")
        self.run_now_btn.setObjectName("secondaryBtn")
        self.close_btn.setObjectName("secondaryBtn")
        self.add_btn.setIcon(_create_line_icon("add-folder"))
        self.remove_btn.setIcon(_create_line_icon("trash", CAT["red"]))
        self.run_now_btn.setIcon(_create_line_icon("play", CAT["crust"]))
        buttons.addWidget(self.add_btn)
        buttons.addWidget(self.run_now_btn)
        buttons.addStretch()
        buttons.addWidget(self.remove_btn)
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

        self.add_btn.clicked.connect(self._add_profile)
        self.remove_btn.clicked.connect(self._remove_selected)
        self.run_now_btn.clicked.connect(self._run_now)
        self.close_btn.clicked.connect(self.accept)
        for button, name, desc in (
            (self.add_btn, self.tr("Add watch profile"), self.tr("Create a local folder watch profile")),
            (self.remove_btn, self.tr("Remove watch profile"), self.tr("Remove the selected watch profile")),
            (self.run_now_btn, self.tr("Run now"), self.tr("Run a one-shot conversion for the selected profile")),
            (self.close_btn, self.tr("Close watch profiles"), self.tr("Close the watch folder profiles dialog")),
        ):
            button.setAccessibleName(name)
            button.setAccessibleDescription(desc)
            button.setStatusTip(desc)
        self._refresh()
        self._update_actions()

    def _refresh(self):
        self.table.setRowCount(len(self._profiles))
        for i, p in enumerate(self._profiles):
            values = (
                p.get("source", ""),
                p.get("output", ""),
                p.get("preset", "Default"),
                self.tr("On demand"),
                p.get("last_run") or self.tr("Never"),
                str(p.get("last_count", 0)),
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                self.table.setItem(i, col, item)
            error = p.get("last_error")
            status_text = error if error else (self.tr("OK") if p.get("last_run") else self.tr("Ready"))
            item = QTableWidgetItem(status_text)
            item.setToolTip(status_text)
            if error:
                item.setForeground(QColor(CAT["red"]))
            self.table.setItem(i, 6, item)
        self.table.resizeColumnsToContents()
        total = len(self._profiles)
        if total == 0:
            text = self.tr("No watch profiles have been configured.")
            tone = "ready"
        else:
            text = self.tr(
                "{} on-demand profile; select one and click Run Now."
                if total == 1
                else "{} on-demand profiles; select one and click Run Now."
            ).format(total)
            tone = "success"
        if self._read_only:
            text = self.tr(
                "These profiles were saved by a newer version of ImgConverter. "
                "They're read-only here, so changes aren't saved."
            )
            tone = "warning"
        _set_dialog_status(self.status_label, text, tone)
        self.empty_label.setVisible(total == 0)
        self.table.setVisible(total > 0)
        self._update_actions()

    def _selected_profile(self) -> tuple[int, dict] | tuple[None, None]:
        row = self.table.currentRow()
        if 0 <= row < len(self._profiles):
            return row, self._profiles[row]
        return None, None

    def _update_actions(self):
        _row, profile = self._selected_profile()
        has_selection = profile is not None and not self._run_active
        self.add_btn.setEnabled(not self._run_active and not self._read_only)
        self.remove_btn.setEnabled(has_selection and not self._read_only)
        self.run_now_btn.setEnabled(has_selection)

    def _add_profile(self):
        src = QFileDialog.getExistingDirectory(self, self.tr("Select Watch Folder"))
        if not src:
            return
        out = QFileDialog.getExistingDirectory(self, self.tr("Select Output Folder"))
        if not out:
            _set_dialog_status(
                self.status_label,
                self.tr("Choose an output folder before saving the profile."),
                "warning",
            )
            return

        path_error = _watch_profile_path_error(src, out)
        if path_error:
            _set_dialog_status(self.status_label, path_error, "warning")
            return

        source_key = _watch_profile_path_key(src)
        output_key = _watch_profile_path_key(out)
        if any(
            _watch_profile_path_key(profile.get("source", "")) == source_key
            and _watch_profile_path_key(profile.get("output", "")) == output_key
            for profile in self._profiles
        ):
            _set_dialog_status(
                self.status_label,
                self.tr("A profile for these source and output folders already exists."),
                "warning",
            )
            return

        presets = list(list_presets().keys())
        if presets:
            preset_name, ok = QInputDialog.getItem(
                self, self.tr("Watch Profile Preset"), self.tr("Preset"), presets, 0, False,
            )
            if not ok:
                return
        else:
            preset_name = "Default"
        if preset_name != "Default" and load_preset(preset_name) is None:
            _set_dialog_status(
                self.status_label,
                self.tr("The selected preset is no longer available. Choose another preset."),
                "warning",
            )
            return
        self._profiles.append({
            "source": src,
            "output": out,
            "preset": preset_name,
            "enabled": True,
            "last_run": None,
            "last_error": None,
        })
        _save_watch_profiles(self._profiles)
        self._refresh()

    def _remove_selected(self):
        row, profile = self._selected_profile()
        if row is not None and profile is not None:
            source = str(profile.get("source", ""))
            self._profiles.pop(row)
            _save_watch_profiles(self._profiles)
            self._refresh()
            label = Path(source).name or source or "profile"
            self.status_label.setText(self.tr("Removed watch profile: {}.").format(label))
            if self.table.rowCount():
                self.table.selectRow(min(row, self.table.rowCount() - 1))

    def _run_now(self):
        row, profile = self._selected_profile()
        if row is None or profile is None:
            return
        src = profile.get("source", "")
        out = profile.get("output", "")
        preset_name = profile.get("preset", "Default")
        if not src or not Path(src).is_dir():
            _set_dialog_status(self.status_label, self.tr("Source folder not found: {}.").format(src), "danger")
            return
        preset = {} if preset_name == "Default" else load_preset(preset_name)
        if preset is None:
            _set_dialog_status(
                self.status_label,
                self.tr("Preset '{}' is no longer available. Choose another preset or remove this profile.").format(
                    preset_name
                ),
                "danger",
            )
            return
        self._run_active = True
        self._run_now_cancelled = False
        self._update_actions()
        _set_dialog_status(
            self.status_label,
            self.tr("Scanning {} for files to convert...").format(Path(src).name),
            "active",
        )
        self.run_progress.setRange(0, 0)
        self.run_progress.setFormat(self.tr("Scanning source folder..."))
        self.run_progress.setProperty("tone", "active")
        _refresh_widget_style(self.run_progress)
        self.run_progress.setVisible(True)

        opts = _convert_options_from_preset(preset, Path(src))
        if not out:
            out = str(Path(src) / "converted")
        output_dir = Path(out)
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._run_active = False
            self.run_progress.setVisible(False)
            self._update_actions()
            _set_dialog_status(
                self.status_label,
                self.tr("Could not create the output folder: {}.").format(exc),
                "danger",
            )
            return

        self._run_now_row = row
        worker_parent = self.parent() or QApplication.instance()
        self._run_now_worker = _RunNowWorker(Path(src), output_dir, opts, parent=worker_parent)
        self._run_now_worker.scan_ready.connect(self._on_run_now_scan_ready)
        self._run_now_worker.progress.connect(self._on_run_now_progress)
        self._run_now_worker.finished_run.connect(self._on_run_now_done)
        self._run_now_worker.finished.connect(self._run_now_worker.deleteLater)
        self._run_now_worker.start()

    def _on_run_now_scan_ready(self, total: int):
        self._run_now_total = total
        self.run_progress.setRange(0, max(total, 1))
        self.run_progress.setValue(0)
        self.run_progress.setFormat(
            self.tr("Converting %v of {} files").format(total)
            if total else self.tr("Nothing new to convert")
        )
        if total:
            _set_dialog_status(
                self.status_label,
                self.tr("Found {} files. Conversion is running in the background...").format(total),
                "active",
            )

    def _on_run_now_progress(self, current: int, total: int):
        self.run_progress.setMaximum(max(total, 1))
        self.run_progress.setValue(current)

    def _on_run_now_done(self, ok_count: int, fail_count: int, skipped: int, error: str):
        from datetime import datetime
        row = self._run_now_row
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        cancelled = error == "cancelled" or self._run_now_cancelled
        if row is not None and 0 <= row < len(self._profiles):
            self._profiles[row]["last_run"] = now_str
            self._profiles[row]["last_count"] = ok_count
            self._profiles[row]["last_error"] = "cancelled" if cancelled else (
                f"{fail_count} failed" if fail_count else None
            )
            _save_watch_profiles(self._profiles)
        self._run_active = False
        self._run_now_cancelled = False
        self._run_now_worker = None
        self._refresh()
        self.run_progress.setVisible(False)
        self._update_actions()
        if error:
            _set_dialog_status(self.status_label, self.tr("Run failed: {}.").format(error), "danger")
        elif getattr(self, "_run_now_total", 0) == 0:
            _set_dialog_status(
                self.status_label,
                self.tr("There's nothing new to convert in this watch folder."),
                "warning",
            )
        else:
            tone = "warning" if fail_count else "success"
            _set_dialog_status(
                self.status_label,
                self.tr("Run complete: {} converted, {} failed, {} skipped.").format(
                    ok_count, fail_count, skipped
                ),
                tone,
            )

    def done(self, result):
        worker = self._run_now_worker
        if self._run_active:
            self._run_now_cancelled = True
            row = getattr(self, "_run_now_row", None)
            if row is not None and 0 <= row < len(self._profiles):
                self._profiles[row]["last_error"] = "cancelled"
                _save_watch_profiles(self._profiles)
            self._run_active = False
        if worker is not None:
            for signal, slot in (
                (worker.scan_ready, self._on_run_now_scan_ready),
                (worker.progress, self._on_run_now_progress),
                (worker.finished_run, self._on_run_now_done),
            ):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            worker.stop()
            self._run_now_worker = None
        super().done(result)


WORKFLOW_TONE_BY_STATE = {
    "ready": "ready",
    "ready to scan": "ready",
    "ready to convert": "success",
    "complete": "success",
    "stopped": "warning",
    "partial failure": "warning",
    "support bundle exported": "success",
    "scanning": "active",
    "converting": "active",
    "paused": "warning",
    "stopping": "warning",
    "in-place mode": "warning",
    "needs input": "warning",
    "no image": "warning",
    "no files": "warning",
    "no report": "warning",
    "review log": "warning",
    "blocked": "danger",
    "failed": "danger",
    "export failed": "danger",
}


class DuplicateReviewDialog(QDialog):
    def __init__(self, groups: list[list[Path]], parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Duplicate Review"))
        _restore_dialog_geometry(self, 780, 500)
        self.skip_set: set[Path] = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        _add_dialog_header(
            layout,
            self.tr("Review"),
            self.tr("Near-duplicate choices"),
            self.tr("Choose which files to skip before conversion. The largest file in each group is kept by default."),
        )

        total_files = sum(len(g) for g in groups)
        hint = QLabel(self.tr(
            "{} near-duplicate group · {} files reviewed."
            if len(groups) == 1
            else "{} near-duplicate groups · {} files reviewed."
        ).format(len(groups), total_files))
        hint.setObjectName("dialogStatus")
        hint.setProperty("tone", "warning")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([self.tr("Group"), self.tr("File"), self.tr("Size"), self.tr("Skip")])
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in (0, 2, 3):
            self.table.horizontalHeader().setSectionResizeMode(
                c, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setAccessibleName(self.tr("Duplicate image groups"))
        self.table.setAccessibleDescription(self.tr("Check files to exclude from this conversion batch"))
        _configure_inventory_table(self.table)
        layout.addWidget(self.table)

        self._populating = True
        row_idx = 0
        for gi, group in enumerate(groups, start=1):
            sorted_group = sorted(group, key=_size_or_zero, reverse=True)
            for fi, f in enumerate(sorted_group):
                self.table.insertRow(row_idx)
                self.table.setItem(row_idx, 0, QTableWidgetItem(f"#{gi}"))
                name_item = QTableWidgetItem(f.name)
                name_item.setToolTip(str(f))
                self.table.setItem(row_idx, 1, name_item)
                size = _size_or_zero(f)
                self.table.setItem(row_idx, 2, QTableWidgetItem(_fmt_size(size)))
                action_item = QTableWidgetItem(self.tr("Keep") if fi == 0 else self.tr("Skip this file"))
                action_item.setData(Qt.ItemDataRole.UserRole, str(f))
                action_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                action_item.setCheckState(
                    Qt.CheckState.Unchecked if fi == 0 else Qt.CheckState.Checked
                )
                if fi > 0:
                    action_item.setForeground(QColor(CAT["yellow"]))
                    self.skip_set.add(f)
                self.table.setItem(row_idx, 3, action_item)
                row_idx += 1
        self._populating = False
        self.table.itemChanged.connect(self._on_item_changed)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.skip_label = QLabel()
        self.skip_label.setObjectName("dialogHint")
        self._update_skip_label()
        buttons.addWidget(self.skip_label)
        buttons.addStretch()
        apply_btn = QPushButton(self.tr("Apply Skips"))
        apply_btn.setObjectName("primaryBtn")
        apply_btn.clicked.connect(self.accept)
        buttons.addWidget(apply_btn)
        keep_all_btn = QPushButton(self.tr("Keep All Files"))
        keep_all_btn.setObjectName("secondaryBtn")
        keep_all_btn.clicked.connect(self._keep_all)
        keep_all_btn.setAccessibleName(self.tr("Keep all duplicate files"))
        keep_all_btn.setAccessibleDescription(self.tr("Convert every file without applying duplicate skips"))
        buttons.addWidget(keep_all_btn)
        layout.addLayout(buttons)

    def _on_item_changed(self, item: QTableWidgetItem):
        if self._populating or item.column() != 3:
            return
        path = Path(str(item.data(Qt.ItemDataRole.UserRole)))
        should_skip = item.checkState() == Qt.CheckState.Checked
        if should_skip:
            self.skip_set.add(path)
            item.setText(self.tr("Skip this file"))
            item.setForeground(QColor(CAT["yellow"]))
        else:
            self.skip_set.discard(path)
            item.setText(self.tr("Keep"))
            item.setForeground(QColor(CAT["text"]))
        self._update_skip_label()

    def _update_skip_label(self):
        count = len(self.skip_set)
        self.skip_label.setText(self.tr(
            "{} file will be skipped; originals are unchanged."
            if count == 1
            else "{} files will be skipped; originals are unchanged."
        ).format(count))

    def _keep_all(self):
        self._populating = True
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 3)
            if item:
                item.setCheckState(Qt.CheckState.Unchecked)
                item.setText(self.tr("Keep"))
                item.setForeground(QColor(CAT["text"]))
        self._populating = False
        self.skip_set.clear()
        self._update_skip_label()
        self.accept()


class CommandPaletteDialog(QDialog):
    command_selected = pyqtSignal(str)

    def __init__(self, commands: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Command Palette"))
        _restore_dialog_geometry(self, 500, 380)
        self.setStyleSheet(
            f"CommandPaletteDialog {{ border: 1px solid {CAT['overlay0']}; "
            f"border-radius: 8px; background: {CAT['base']}; }}"
        )
        self._commands = commands

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        _add_dialog_header(
            layout,
            self.tr("Navigate"),
            self.tr("Commands"),
            self.tr("Search available actions and review why an action is currently unavailable."),
        )

        self._search = QLineEdit()
        self._search.setPlaceholderText(self.tr("Search commands by name..."))
        self._search.setClearButtonEnabled(True)
        self._search.setAccessibleName(self.tr("Command search"))
        self._search.textChanged.connect(self._filter)
        layout.addWidget(self._search)

        self._list = QTableWidget(0, 2)
        self._list.setHorizontalHeaderLabels([self.tr("Command"), self.tr("Status")])
        self._list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._list.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._list.verticalHeader().setVisible(False)
        self._list.setShowGrid(False)
        self._list.doubleClicked.connect(self._on_activate)
        self._list.setAccessibleName(self.tr("Available commands"))
        layout.addWidget(self._list)

        self._empty = QLabel(self.tr("No commands match this search. Try a shorter or broader term."))
        self._empty.setObjectName("noResults")
        self._empty.setWordWrap(True)
        self._empty.setVisible(False)
        layout.addWidget(self._empty)

        button_row = QHBoxLayout()
        button_row.addStretch()
        open_btn = QPushButton(self.tr("Open selected"))
        open_btn.setObjectName("primaryBtn")
        open_btn.clicked.connect(lambda: self._on_activate(self._list.currentIndex()))
        button_row.addWidget(open_btn)
        close_btn = QPushButton(self.tr("Close"))
        close_btn.setObjectName("secondaryBtn")
        close_btn.clicked.connect(self.reject)
        button_row.addWidget(close_btn)
        layout.addLayout(button_row)

        self._populate(commands)
        self._search.setFocus()

    def _populate(self, commands: list[dict]):
        self._list.setRowCount(len(commands))
        for i, cmd in enumerate(commands):
            name_item = QTableWidgetItem(cmd["name"])
            name_item.setData(Qt.ItemDataRole.UserRole, cmd["key"])
            name_item.setToolTip(cmd.get("tooltip", ""))
            self._list.setItem(i, 0, name_item)

            status = cmd.get("status", "")
            status_item = QTableWidgetItem(status)
            if "disabled" in status.lower():
                status_item.setForeground(QColor(CAT["overlay2"]))
                name_item.setForeground(QColor(CAT["overlay2"]))
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self._list.setItem(i, 1, status_item)
        for row in range(self._list.rowCount()):
            if self._list.item(row, 0).flags() & Qt.ItemFlag.ItemIsEnabled:
                self._list.selectRow(row)
                break

    def _filter(self, text: str):
        needle = text.lower()
        matches = 0
        first_enabled = -1
        for row in range(self._list.rowCount()):
            item = self._list.item(row, 0)
            tooltip = item.toolTip().lower() if item else ""
            match = needle in (item.text().lower() if item else "") or needle in tooltip
            self._list.setRowHidden(row, not match)
            if match:
                matches += 1
                if first_enabled < 0 and item.flags() & Qt.ItemFlag.ItemIsEnabled:
                    first_enabled = row
        self._empty.setVisible(matches == 0)
        self._list.setVisible(matches > 0)
        if first_enabled >= 0:
            self._list.selectRow(first_enabled)

    def _on_activate(self, index):
        item = self._list.item(index.row(), 0)
        if item:
            key = item.data(Qt.ItemDataRole.UserRole)
            status = self._list.item(index.row(), 1)
            if status and "disabled" in (status.text() or "").lower():
                return
            self.command_selected.emit(key)
            self.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            current = self._list.currentRow()
            if current >= 0 and not self._list.isRowHidden(current):
                item = self._list.item(current, 0)
                status = self._list.item(current, 1)
                if item and not (status and "disabled" in (status.text() or "").lower()):
                    self.command_selected.emit(item.data(Qt.ItemDataRole.UserRole))
                    self.accept()
                    return
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self._list.setFocus()
            self._list.keyPressEvent(event)
            return
        if event.text() and event.text().isprintable() and self._list.hasFocus():
            self._search.setFocus()
            self._search.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class _ShellIntegrationWorker(QThread):
    """Install or remove shell integration off the GUI thread (Windows 11 adds a package)."""

    done = pyqtSignal(int, str)

    def __init__(self, uninstall: bool, preset_name: str | None, parent=None):
        super().__init__(parent)
        self._uninstall = uninstall
        self._preset_name = preset_name

    def run(self):
        notes: list[str] = []
        try:
            if self._uninstall:
                rc = _install_shell_integration(uninstall=True, notes=notes)
            else:
                rc = _install_shell_integration(uninstall=False, preset_name=self._preset_name, notes=notes)
        except Exception as exc:
            rc = EXIT_INPUT_ERROR
            notes.append(f"{type(exc).__name__}: {exc}".strip())
        self.done.emit(rc, " ".join(notes))


class ShellIntegrationDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Shell Integration"))
        _restore_dialog_geometry(self, 640, 340)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        _add_dialog_header(
            layout,
            self.tr("System"),
            self.tr("File manager integration"),
            self.tr("Add or remove local context-menu actions for image files and folders."),
        )

        self.status_label = QLabel()
        self.status_label.setObjectName("dialogStatus")
        self.status_label.setProperty("tone", "ready")
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName(self.tr("File manager integration status"))
        layout.addWidget(self.status_label)

        cmd_label = QLabel(self.tr("Commands that will be registered:"))
        cmd_label.setObjectName("fieldLabel")
        layout.addWidget(cmd_label)

        self.cmd_view = QPlainTextEdit()
        self.cmd_view.setReadOnly(True)
        self.cmd_view.setMaximumHeight(90)
        self.cmd_view.setAccessibleName(self.tr("Registered command preview"))
        self.cmd_view.setAccessibleDescription(self.tr("Read-only preview of the commands added to the file manager"))
        layout.addWidget(self.cmd_view)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(8)
        preset_label = QLabel(self.tr("Default preset:"))
        preset_label.setObjectName("fieldLabel")
        preset_row.addWidget(preset_label)
        self.preset_combo = QComboBox()
        self.preset_combo.addItem(self.tr("(none)"), None)
        for name in sorted(list_presets().keys()):
            self.preset_combo.addItem(name, name)
        self.preset_combo.setToolTip(self.tr("Preset applied when converting via shell context menu"))
        self.preset_combo.setAccessibleName(self.tr("Default file manager preset"))
        self.preset_combo.setFixedWidth(180)
        self.preset_combo.currentIndexChanged.connect(self._update_command_preview)
        preset_row.addWidget(self.preset_combo)
        preset_row.addStretch()
        layout.addLayout(preset_row)
        self._update_command_preview()

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.install_btn = QPushButton(self.tr("Install Shell Integration"))
        self.install_btn.setObjectName("primaryBtn")
        self.install_btn.clicked.connect(self._install)
        btn_row.addWidget(self.install_btn)

        self.uninstall_btn = QPushButton(self.tr("Uninstall"))
        self.uninstall_btn.setObjectName("secondaryBtn")
        self.uninstall_btn.clicked.connect(self._uninstall)
        btn_row.addWidget(self.uninstall_btn)

        btn_row.addStretch()
        close_btn = QPushButton(self.tr("Close"))
        close_btn.setObjectName("secondaryBtn")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self.result_label = QLabel("")
        self.result_label.setObjectName("dialogStatus")
        self.result_label.setWordWrap(True)
        self.result_label.setVisible(False)
        layout.addWidget(self.result_label)
        layout.addStretch()

        self._detect_state()

    def _selected_preset_name(self) -> str | None:
        value = self.preset_combo.currentData()
        return str(value) if value else None

    def _update_command_preview(self):
        preview = self.tr("Files:   {0}\nFolders: {1}").format(
            *_shell_commands(self._selected_preset_name()))
        self.cmd_view.setPlainText(preview)

    def _detect_state(self):
        system = platform.system()
        installed = False
        if system == "Windows":
            try:
                import winreg
                for key_path in (
                    r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter",
                    # Recognize the pre-v3.7 wildcard registration so the
                    # dialog can guide users to reinstall the image-scoped one.
                    r"Software\Classes\*\shell\ImgConverter",
                ):
                    try:
                        winreg.OpenKey(
                            winreg.HKEY_CURRENT_USER,
                            key_path,
                            0, winreg.KEY_READ,
                        ).Close()
                        installed = True
                        break
                    except (FileNotFoundError, OSError):
                        continue
            except (FileNotFoundError, OSError, ImportError):
                pass
        elif system == "Linux":
            installed = (Path.home() / ".local/share/applications/imgconverter.desktop").exists()
        elif system == "Darwin":
            _set_dialog_status(self.status_label,
                self.tr("macOS: Shell integration uses Automator Quick Actions.\n"
                "See the command preview below for the script to paste into Automator."),
                "warning",
            )
            self.install_btn.setEnabled(False)
            self.uninstall_btn.setEnabled(False)
            return

        if installed:
            _set_dialog_status(self.status_label, self.tr(
                "Shell integration is currently installed ({}).\n"
                "Right-click images or folders in your file manager to convert them."
            ).format(system), "success")
        else:
            _set_dialog_status(self.status_label, self.tr(
                "Shell integration is not installed ({}).\n"
                "Click Install to add context-menu entries for image conversion."
            ).format(system), "ready")

    def _install(self):
        self._start_worker(False)

    def _uninstall(self):
        self._start_worker(True)

    def _start_worker(self, uninstall: bool):
        if getattr(self, "_worker", None) is not None:
            return
        self.install_btn.setEnabled(False)
        self.uninstall_btn.setEnabled(False)
        self.result_label.setVisible(True)
        _set_dialog_status(self.result_label, self.tr("Removing...") if uninstall else self.tr("Installing..."), "ready")
        self._worker = _ShellIntegrationWorker(
            uninstall, None if uninstall else self._selected_preset_name(), self)
        self._worker.done.connect(functools.partial(self._on_worker_done, uninstall))
        self._worker.start()

    def _on_worker_done(self, uninstall: bool, rc: int, detail: str):
        self._worker.wait()
        self._worker = None
        if rc == EXIT_OK:
            message = (self.tr("File manager integration removed.") if uninstall
                       else self.tr("File manager integration installed successfully."))
            _set_dialog_status(self.result_label, f"{message} {detail}".strip(), "success")
        else:
            message = (self.tr("Removal failed. Check permissions and try again.") if uninstall
                       else self.tr("Installation failed. Check permissions and try again."))
            _set_dialog_status(self.result_label, f"{message} {detail}".strip(), "danger")
        self.install_btn.setEnabled(True)
        self.uninstall_btn.setEnabled(True)
        self._detect_state()

    def done(self, result):
        if getattr(self, "_worker", None) is not None:
            self._worker.wait()
        super().done(result)


def _refresh_widget_style(widget):
    """Force Qt to re-evaluate dynamic-property stylesheet selectors."""
    try:
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()
    except Exception:
        pass


MAIN_WINDOW_ACCESSIBILITY_LABELS = (
    ("workflow_state",     "Workflow status",          "Current batch workflow state"),
    ("src_edit",            "Source directory",         "Directory to scan for input images"),
    ("src_btn",             "Choose source folder",     "Open a folder picker for the source directory"),
    ("recent_btn",          "Recent source folders",    "Open recently used source directories"),
    ("dst_edit",            "Output directory",         "Where converted files go (blank = source/converted)"),
    ("dst_btn",             "Choose output folder",     "Open a folder picker for the output directory"),
    ("fmt_combo",           "Output format",            "Target image format (auto/jpeg/png/webp/avif/tiff/jxl)"),
    ("_preset_btn",         "Conversion presets",       "Apply a saved conversion preset"),
    ("quality_slider",      "Quality",                  "Encoder quality 50-100 for JPEG/WebP/AVIF/JXL"),
    ("workers_spin",        "Worker thread count",      "Number of parallel conversion threads"),
    ("recursive_chk",       "Recursive scan",           "Walk subdirectories under the source directory"),
    ("inplace_chk",         "Convert in place",         "Save output next to each source and move the source to the Recycle Bin after output validation"),
    ("skip_existing_chk",   "Skip existing outputs",    "Skip files whose output already exists"),
    ("meta_combo",          "Metadata handling",         "Choose which metadata fields to preserve or strip"),
    ("progressive_jpeg_chk","Progressive JPEG",         "Encode JPEGs as progressive for web delivery"),
    ("jpegli_chk",          "Jpegli encoder",           "Encode JPEGs with Jpegli for smaller files"),
    ("lossless_webp_chk",   "Lossless WebP",            "Save WebP in lossless mode"),
    ("resize_chk",          "Enable resize",            "Resize images during conversion"),
    ("resize_combo",        "Resize mode",              "Max dimension in pixels, or percent scale"),
    ("resize_spin",         "Resize value",             "Numeric value for the chosen resize mode"),
    ("prefix_edit",         "Filename prefix",           "Text added before each output filename"),
    ("suffix_edit",         "Filename suffix",           "Text added after each output filename"),
    ("template_edit",       "Filename template",        "Output filename template with tokens like {stem} {width} {height}"),
    ("dpi_spin",            "DPI override",             "Set output DPI for JPEG/PNG/TIFF, 0 keeps original"),
    ("avif_speed_spin",     "AVIF speed",               "AVIF encoding speed 0-10, lower is slower but smaller"),
    ("frames_combo",        "Multi-frame mode",         "How to handle animated or multi-frame source images"),
    ("tone_map_combo",      "Tone mapping curve",       "Turn HDR (PQ or HLG) pictures into normal ones"),
    ("icc_edit",            "ICC profile override",     "Embed a specific ICC profile or leave blank to keep source"),
    ("watermark_edit",      "Watermark specification",  "Watermark text or image with position and opacity"),
    ("canvas_edit",         "Canvas size",              "Pad output to WxH canvas with background fill"),
    ("canvas_bg_edit",      "Canvas background",        "Canvas background color: transparent, hex, or named color"),
    ("background_edit",     "JPEG background",          "Color behind see-through areas in JPEG files, as #RRGGBB or a color name"),
    ("background_btn",      "Pick the JPEG background", "Open the color picker for the JPEG background"),
    ("exclude_edit",        "Exclude patterns",         "Semicolon-separated glob patterns to skip during scan"),
    ("max_file_size_edit",  "Maximum input file size",  "Skip files larger than this size, such as 500MB or 2GB"),
    ("max_pixels_spin",     "Maximum decoded pixels",   "Reject source images larger than this decoded pixel budget"),
    ("max_decoded_bytes_edit", "Maximum decoded bytes",  "Reject source images whose estimated pixels exceed this byte budget"),
    ("max_frames_spin",     "Maximum decoded frames",   "Reject animated or multi-page sources above this frame budget"),
    ("max_decode_seconds_spin", "Maximum decode time",   "Reject a source when decoding exceeds this time budget; zero disables it"),
    ("edit_preset_combo",   "Edit look preset",          "Named adjustment look applied before explicit edit controls"),
    ("social_combo",        "Social canvas preset",      "Pad output to a selected social-media canvas when Canvas is blank"),
    ("brightness_spin",     "Brightness adjustment",     "Adjust brightness from minus 100 to plus 100"),
    ("contrast_spin",       "Contrast adjustment",       "Adjust contrast from minus 100 to plus 100"),
    ("saturation_spin",     "Saturation adjustment",     "Adjust saturation from minus 100 to plus 100"),
    ("sharpness_spin",      "Sharpness adjustment",      "Adjust sharpening from 0 to 100"),
    ("blur_spin",           "Gaussian blur",             "Apply Gaussian blur from 0 to 20 pixels"),
    ("hue_spin",            "Hue rotation",              "Rotate hue from 0 to 360 degrees"),
    ("grayscale_chk",       "Grayscale effect",          "Convert output colors to grayscale"),
    ("sepia_chk",           "Sepia effect",              "Apply a warm sepia tone to output"),
    ("invert_chk",          "Invert effect",             "Invert output colors"),
    ("vignette_spin",       "Vignette effect",            "Darken image edges from 0 to 100 percent"),
    ("grain_spin",          "Film grain effect",         "Add film grain from 0 to 100 percent"),
    ("tint_edit",           "Color tint",                "Apply a COLOR@STRENGTH tint"),
    ("border_width_spin",   "Border width",              "Add a solid border from 0 to 100 pixels"),
    ("border_color_edit",   "Border color",              "Choose border color as #RRGGBB or a named color"),
    ("xmp_sidecar_chk",     "Emit XMP sidecar",         "Write .xmp sidecar alongside output"),
    ("keep_dates_chk",      "Keep file dates",          "Give converted files the original's modified and created dates"),
    ("recompress_chk",      "Lossless JPEG recompress", "Pixel-lossless JPEG size reduction via jpegoptim/jpegtran"),
    ("only_if_smaller_chk", "Only if smaller",          "Discard output when not meaningfully smaller than input"),
    ("target_kb_spin",      "Target file size KB",      "Binary-search quality to hit a target output size in KB"),
    ("target_psnr_spin",    "Target PSNR",              "Use the lowest quality whose PSNR reaches this many dB"),
    ("target_ssim2_spin",   "Target SSIMULACRA2",       "Use the lowest quality whose SSIMULACRA2 score reaches this"),
    ("verify_quality_chk",  "Check quality after saving", "Score each output against its original"),
    ("avif_codec_combo",    "AVIF codec",               "AVIF encoder: auto or aom; rav1e and svt need a Pillow built with them"),
    ("png_lossy_chk",       "Lossy PNG",                "Run pngquant for lossy PNG size reduction"),
    ("chroma_chk",          "Chroma subsampling",       "Use 4:2:0 chroma for smaller JPEG files"),
    ("srgb_chk",            "Convert to sRGB",          "Convert embedded ICC profiles to sRGB"),
    ("structure_chk",       "Preserve folder structure", "Mirror source directory layout in output"),
    ("only_if_smaller_spin","Only-if-smaller threshold", "Percentage by which output must be smaller"),
    ("png_level_spin",      "PNG compression level",    "PNG compression 1 (fast) to 9 (smallest)"),
    ("tiff_comp_combo",     "TIFF compression",         "TIFF compression: None, LZW, or Deflate"),
    ("filter_toggle",       "Input format filters",     "Show or hide input format family filters"),
    ("adv_toggle",          "Advanced output controls", "Show or hide advanced output controls"),
    ("scan_btn",            "Scan source",              "Scan the selected source for supported images"),
    ("convert_btn",         "Convert batch",            "Start converting the scanned batch"),
    ("stop_btn",            "Cancel conversion",        "Stop the current conversion batch"),
    ("pause_btn",           "Pause or resume conversion", "Pause or resume the current conversion batch"),
    ("paste_btn",           "Paste image",              "Paste an image from clipboard as input"),
    ("manage_plugins_btn",  "Plugin trust",             "Review plugin trust status and trust or untrust plugin files"),
    ("watch_folders_btn",   "Watch folder profiles",    "Manage local hot-folder conversion profiles"),
    ("history_btn",         "Batch history",            "Review redacted local batch session history"),
    ("more_btn",            "More tools",               "Open additional tools and exports"),
    ("shell_btn",           "File manager integration", "Manage local file-manager context-menu integration"),
    ("dedup_btn",           "Find similar images",       "Review near-duplicate images in the scanned batch"),
    ("auto_open_chk",       "Auto-open output",         "Automatically open the output folder when conversion finishes"),
    ("when_done_combo",     "When done action",         "Choose what happens after conversion finishes"),
    ("open_output_btn",     "Open output folder",       "Open the most recent output folder"),
    ("export_log_btn",      "Export log",               "Save the conversion log as a text file"),
    ("export_csv_btn",      "Export report",            "Export conversion results as a CSV or JSON report"),
    ("export_support_btn",  "Export support bundle",    "Save redacted diagnostics for support"),
    ("clear_log_btn",       "Clear log",                "Clear the activity log"),
    ("log_view",             "Activity log",             "Conversion activity log showing scan and conversion messages"),
    ("progress_bar",         "Conversion progress",      "Percentage progress of the current batch conversion"),
    ("activity_toggle",      "Toggle activity details",  "Show or hide detailed conversion activity"),
    ("_log_filter_edit",     "Log filter",               "Type to filter log lines by keyword"),
)


# ── Main Window ───────────────────────────────────────────────────────────────

class _Notice(QFrame):
    """A message with an action. It stays until it's used, closed or replaced."""

    def __init__(self, text: str, action: str, on_action, close_label: str, parent=None):
        super().__init__(parent)
        self.setObjectName("notice")
        self.setAccessibleName(text)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 8, 8)
        row.setSpacing(10)
        self.label = QLabel(text)
        self.label.setObjectName("noticeText")
        self.label.setWordWrap(True)
        row.addWidget(self.label, 1)
        self.action_btn = QPushButton(action)
        self.action_btn.setObjectName("secondaryBtn")
        self.action_btn.setAccessibleDescription(text)
        self.action_btn.clicked.connect(lambda _checked=False: on_action())
        self.action_btn.setVisible(bool(action))
        row.addWidget(self.action_btn)
        self.close_btn = QPushButton(close_label)
        self.close_btn.setObjectName("miniBtn")
        self.close_btn.clicked.connect(self.hide)
        row.addWidget(self.close_btn)


class MainWindow(QMainWindow):
    unexpected_error = pyqtSignal(str, str)  # the error and its log file, from any thread

    def __init__(self):
        super().__init__()
        self.setWindowTitle(self.tr("ImgConverter v{}").format(APP_VERSION))
        self.setMinimumSize(760, 560)
        self.resize(1240, 820)
        self.setAcceptDrops(True)

        self._icon = _create_app_icon()
        self.setWindowIcon(self._icon)

        self.settings = _app_settings()
        self._settings_schema_supported = True
        self._scan_result: ScanResult | None = None
        self._worker: ConvertWorker | None = None
        self._update_worker: _UpdateCheckWorker | None = None
        self._closing = False
        self._deferred_close = False
        self._dedup_worker = None
        self._undo_worker: _UndoWorker | None = None
        self._old_loaders: list[_ThumbnailLoader] = []
        self._compare_dialog: CompareDialog | None = None
        self._suggested_output = ""
        self._used_up_scan = None  # the list an in-place batch made out of date
        self._resumable: tuple[Path, list[Path]] | None = None  # a journal and its files left
        self._run_output: Path | None = None  # where the last batch saved to
        self._undoing = []
        self._results: list[ConvertResult] = []
        self._result_dst_by_src: dict[str, Path] = {}  # keyed by str(src_path)
        self._convert_start_time: float = 0.0
        self._paused_total: float = 0.0
        self._pause_start: float = 0.0
        self._last_ok_dst: Path | None = None
        self._last_history_id: str | None = None
        self._current_preset_name = "Manual"
        self._ok_count = 0
        self._skip_count = 0
        self._fail_count = 0
        self._saved_bytes = 0
        self._file_start_time: float = 0.0
        self._file_display_name: str = ""
        self._file_timer = QTimer(self)
        self._file_timer.setInterval(500)
        self._file_timer.timeout.connect(self._update_file_elapsed)

        # System tray for completion notifications
        self._tray = QSystemTrayIcon(self._icon, self)

        self._build_ui()
        self.unexpected_error.connect(self._on_unexpected_error)
        self._apply_dark_titlebar()
        self._init_taskbar_progress()
        self._restore_state()
        self._apply_accessibility_labels()
        self._log_startup()
        self._offer_resume()
        _diag_log(f"ImgConverter v{APP_VERSION} started (GUI mode)")
        # Optional update check — defer so we don't block startup paint.
        QTimer.singleShot(2000, self._maybe_check_for_update)

    def _open_command_palette(self):
        has_scan = self._scan_result is not None and bool(self._scan_result.files)
        is_converting = self._worker is not None and self._worker.isRunning()
        def command(key: str, name: str, tooltip: str, status: str = ""):
            return {
                "key": key,
                "name": self.tr(name),
                "tooltip": self.tr(tooltip),
                "status": self.tr(status) if status else "",
            }

        commands = [
            command("scan", "Scan source", "Scan the source folder for supported image files",
                    "" if not is_converting else "Disabled (converting)"),
            command("convert", "Convert batch", "Convert all scanned files",
                    "" if has_scan and not is_converting else "Disabled (no scan)" if not has_scan else "Disabled (converting)"),
            command("open_output", "Open output folder", "Open the output folder in the file manager",
                    "" if self._last_ok_dst else "Disabled (no output yet)"),
            command("paste", "Paste clipboard image", "Paste an image from the clipboard"),
            command("plugins", "Manage plugins", "Review plugin trust status"),
            command("watch", "Watch folder profiles", "Manage hot-folder watch profiles"),
            command("history", "Batch history", "Review local batch history"),
            command("shell", "Shell integration", "Manage context-menu integration"),
            command("duplicates", "Check duplicates", "Find near-duplicate images",
                    "" if has_scan else "Disabled (scan first)"),
            command("export_log", "Export log", "Save the activity log to a file"),
            command("export_csv", "Export CSV report", "Export conversion results as CSV"),
            command("support", "Export support bundle", "Save redacted diagnostics"),
            command("clear_log", "Clear log", "Clear the activity log"),
        ]
        dialog = CommandPaletteDialog(commands, self)
        dialog.command_selected.connect(self._run_palette_command)
        _exec_dialog_and_delete(dialog)

    def _run_palette_command(self, key: str):
        dispatch = {
            "scan": self._scan,
            "convert": self._convert,
            "open_output": self._open_output,
            "paste": self._paste_clipboard,
            "plugins": self._open_plugin_trust,
            "watch": self._open_watch_folders,
            "history": self._open_batch_history,
            "shell": self._open_shell_integration,
            "duplicates": self._check_duplicates,
            "export_log": self._export_log,
            "export_csv": self._export_csv,
            "support": self._export_support_bundle,
            "clear_log": self._clear_log,
        }
        handler = dispatch.get(key)
        if handler:
            handler()

    def _select_gui_locale(self, preference: str):
        if preference not in GUI_LOCALE_NAMES and preference != "system":
            return
        self.settings.setValue(GUI_LOCALE_SETTING, preference)
        self.settings.sync()
        for code, action in getattr(self, "_locale_actions", {}).items():
            action.setChecked(code == preference)
        for combo_name in ("nav_locale_combo", "tools_locale_combo"):
            combo = getattr(self, combo_name, None)
            if combo is None:
                continue
            index = combo.findData(preference)
            if index >= 0 and index != combo.currentIndex():
                combo.blockSignals(True)
                combo.setCurrentIndex(index)
                combo.blockSignals(False)
        label = self._gui_locale_label(preference)
        self.status_bar.showMessage(
            self.tr("Language preference saved: {}. Restart ImgConverter to apply.").format(label),
            8000,
        )

    def _gui_locale_label(self, code: str) -> str:
        return {
            "system": self.tr("System default"),
            "en": self.tr("English"),
            "es": self.tr("Español"),
        }.get(code, self.tr("System default"))

    def _apply_accessibility_labels(self):
        """Attach screen-reader-friendly accessible names + status tips.

        Qt screen-reader interop on Windows / macOS / Linux relies on
        QWidget.setAccessibleName / setAccessibleDescription. This pass
        labels every primary control on MainWindow so JAWS / NVDA /
        VoiceOver / Orca announce something meaningful instead of the
        default Qt class name.
        """
        for attr, name, desc in MAIN_WINDOW_ACCESSIBILITY_LABELS:
            w = getattr(self, attr, None)
            if w is None:
                continue
            try:
                translated_name = self.tr(name)
                translated_desc = self.tr(desc)
                w.setAccessibleName(translated_name)
                w.setAccessibleDescription(translated_desc)
                if hasattr(w, "setStatusTip"):
                    w.setStatusTip(translated_desc)
            except Exception:
                pass

    def _maybe_check_for_update(self):
        """Throttled GitHub release check — opt-in, off by default. 24-hour cooldown.

        Runs the network call in a background thread so DNS/TLS latency
        never freezes the GUI.
        """
        try:
            if self._closing or (self._update_worker and self._update_worker.isRunning()):
                return
            if not self._update_check_enabled():
                return
            import time as _time
            last = float(self.settings.value("last_update_check", 0) or 0)
            if _time.time() - last < 86400:
                return
            self.settings.setValue("last_update_check", _time.time())

            self._update_worker = _UpdateCheckWorker(self)
            self._update_worker.result.connect(self._on_update_result)
            self._update_worker.start()
        except Exception:
            pass

    def _update_check_enabled(self) -> bool:
        enabled = self.settings.value("update_check_enabled", False)
        return enabled == "true" or enabled is True

    def _set_update_check(self, enabled: bool):
        self.settings.setValue("update_check_enabled", bool(enabled))
        if enabled:
            self.settings.setValue("last_update_check", 0)  # look now, not tomorrow
            self._maybe_check_for_update()
        else:
            self._hide_notice("update")

    def _on_update_result(self, latest: str):
        if self._closing:
            return
        page = "https://github.com/SysAdminDoc/ImgConverter/releases/latest"
        self._log(f"[UPDATE] ImgConverter v{latest} is available ({page})")
        _diag_log(f"Update available: v{latest}")
        self._show_notice(
            "update", self.tr("ImgConverter v{} is available.").format(latest),
            self.tr("Open the download page"), lambda: _open_path(page),
        )

    def _log_startup(self):
        """Log startup readiness without flooding the first-run activity view."""
        self._log(f"ImgConverter v{APP_VERSION} ready.")
        # Core dependency versions
        from PIL import __version__ as pil_ver
        from PyQt6.QtCore import PYQT_VERSION_STR
        heif_ver = getattr(pillow_heif, "__version__", "unknown")
        _diag_log(f"Pillow {pil_ver}, pillow-heif {heif_ver}, PyQt6 {PYQT_VERSION_STR}")
        # Optional dependency versions
        opt_vers = []
        if HAS_RAWPY:
            opt_vers.append(f"rawpy {getattr(rawpy, '__version__', '?')}")
        if HAS_JXL:
            opt_vers.append(f"pillow-jxl {getattr(pillow_jxl, '__version__', '?')}")
        if opt_vers:
            _diag_log(f"Optional dependencies: {', '.join(opt_vers)}")
        self._log(f"Input formats ready: {get_format_support_summary()}")
        missing = []
        if not HAS_JXL:
            missing.append("JPEG XL (pip install pillow-jxl-plugin)")
        if not HAS_RAWPY:
            missing.append("Camera RAW (pip install rawpy)")
        if not HAS_RESVG:
            missing.append("SVG (pip install resvg-py)")
        if not HAS_PDFIUM:
            missing.append("PDF (pip install pypdfium2)")
        if missing:
            self._log(f"Optional add-ons unavailable: {', '.join(missing)}")
        if HAS_EXIFTOOL:
            _diag_log(f"ExifTool: {EXIFTOOL_PATH}")
        else:
            self._log("[WARN] ExifTool not found - extended metadata recovery is disabled.")
        exts = sorted(get_supported_extensions())
        _diag_log(f"Scanning extensions: {' '.join(exts)}")
        self._log("")

    def _update_title(self, state: str = "base", **kwargs):
        """Update window title bar with contextual info."""
        if state == "scanned":
            count = kwargs.get("count", 0)
            self.setWindowTitle(self.tr("ImgConverter v{} -- {} files").format(APP_VERSION, count))
        elif state == "converting":
            current = kwargs.get("current", 0)
            total = kwargs.get("total", 0)
            self.setWindowTitle(self.tr("ImgConverter v{} -- Converting {}/{}").format(
                APP_VERSION, current, total
            ))
        elif state == "done":
            ok = kwargs.get("ok", 0)
            fail = kwargs.get("fail", 0)
            self.setWindowTitle(self.tr(
                "ImgConverter v{} -- Done ({} converted, {} failed)"
            ).format(APP_VERSION, ok, fail))
        else:
            self.setWindowTitle(self.tr("ImgConverter v{}").format(APP_VERSION))

    def _apply_dark_titlebar(self):
        """Apply dark title bar on Windows 10 19041+ / Windows 11."""
        if platform.system() != "Windows":
            return
        try:
            hwnd = int(self.winId())
            value = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 20, ctypes.byref(value), ctypes.sizeof(value)
            )
        except Exception:
            pass

    def _init_taskbar_progress(self):
        self._taskbar_hwnd = None
        if platform.system() != "Windows":
            return
        try:
            import ctypes.wintypes
            _CoInitialize = ctypes.windll.ole32.CoInitialize
            _CoCreateInstance = ctypes.windll.ole32.CoCreateInstance
            _GUID = ctypes.c_char * 16
            # CLSID_TaskbarList {56FDF344-FD6D-11D0-958A-006097C9A090}
            clsid = _GUID(
                b'\x44\xf3\xfd\x56\x6d\xfd\xd0\x11\x95\x8a\x00\x60\x97\xc9\xa0\x90'
            )
            # IID_ITaskbarList3 {EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}
            iid = _GUID(
                b'\x91\xfb\x1a\xea\x28\x9e\x86\x4b\x90\xe9\x9e\x9f\x8a\x5e\xef\xaf'
            )
            _CoInitialize(None)
            tbptr = ctypes.c_void_p()
            hr = _CoCreateInstance(
                ctypes.byref(clsid), None, 1,
                ctypes.byref(iid), ctypes.byref(tbptr),
            )
            if hr == 0 and tbptr.value:
                self._taskbar_hwnd = int(self.winId())
                self._taskbar_ptr = tbptr
            else:
                self._taskbar_ptr = None
        except Exception:
            self._taskbar_ptr = None

    def _set_taskbar_progress(self, current: int, total: int):
        if not getattr(self, "_taskbar_ptr", None) or not self._taskbar_hwnd:
            return
        try:
            vt = ctypes.cast(
                ctypes.cast(self._taskbar_ptr, ctypes.POINTER(ctypes.c_void_p))[0],
                ctypes.POINTER(ctypes.c_void_p),
            )
            SetProgressValue = ctypes.CFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_ulonglong, ctypes.c_ulonglong,
            )(vt[9])
            SetProgressState = ctypes.CFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            )(vt[10])
            SetProgressState(self._taskbar_ptr, self._taskbar_hwnd, 0x2)
            SetProgressValue(self._taskbar_ptr, self._taskbar_hwnd, current, total)
        except Exception:
            pass

    def _clear_taskbar_progress(self):
        if not getattr(self, "_taskbar_ptr", None) or not self._taskbar_hwnd:
            return
        try:
            vt = ctypes.cast(
                ctypes.cast(self._taskbar_ptr, ctypes.POINTER(ctypes.c_void_p))[0],
                ctypes.POINTER(ctypes.c_void_p),
            )
            SetProgressState = ctypes.CFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
            )(vt[10])
            SetProgressState(self._taskbar_ptr, self._taskbar_hwnd, 0x0)
        except Exception:
            pass

    def _build_navigation_rail(self) -> QFrame:
        rail = QFrame()
        rail.setObjectName("navRail")
        rail.setFixedWidth(214)
        rail.setAccessibleName(self.tr("Primary navigation"))
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(12, 18, 12, 14)
        layout.setSpacing(8)

        brand = QFrame()
        brand.setObjectName("navBrand")
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(8, 0, 4, 18)
        brand_layout.setSpacing(10)
        brand_icon = QLabel()
        brand_icon.setPixmap(self._icon.pixmap(QSize(38, 38)))
        brand_icon.setFixedSize(40, 40)
        brand_icon.setAccessibleName(self.tr("ImgConverter app icon"))
        brand_layout.addWidget(brand_icon)
        brand_copy = QVBoxLayout()
        brand_copy.setSpacing(0)
        self.nav_brand_title = QLabel(self.tr("ImgConverter"))
        self.nav_brand_title.setObjectName("navBrandTitle")
        self.nav_version = QLabel(self.tr("v{}").format(APP_VERSION))
        self.nav_version.setObjectName("navVersion")
        brand_copy.addWidget(self.nav_brand_title)
        brand_copy.addWidget(self.nav_version)
        brand_layout.addLayout(brand_copy, 1)
        layout.addWidget(brand)

        self._nav_buttons: dict[str, QPushButton] = {}
        nav_items = (
            ("convert", self.tr("Convert"), "export"),
            ("history", self.tr("History"), "history"),
            ("watch", self.tr("Watch folders"), "watch"),
            ("plugins", self.tr("Plugins"), "plugins"),
            ("tools", self.tr("Tools"), "file-manager"),
        )
        for key, label, icon_name in nav_items:
            button = QPushButton(label)
            button.setObjectName("navButton")
            button.setIcon(_create_line_icon(icon_name, CAT["subtext1"], 20))
            button.setIconSize(QSize(20, 20))
            button.setProperty("fullText", label)
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.clicked.connect(
                lambda _checked=False, page_key=key: self._select_workspace_page(page_key)
            )
            self._nav_buttons[key] = button
            layout.addWidget(button)

        layout.addStretch(1)

        privacy_row = QHBoxLayout()
        privacy_row.setContentsMargins(8, 0, 0, 0)
        privacy_row.setSpacing(7)
        privacy_dot = QLabel("●")
        privacy_dot.setStyleSheet(f"color: {CAT['green']}; background: transparent;")
        privacy_row.addWidget(privacy_dot)
        self.nav_privacy_label = QLabel(self.tr("Local only"))
        self.nav_privacy_label.setObjectName("privacyLabel")
        privacy_row.addWidget(self.nav_privacy_label)
        privacy_row.addStretch()
        layout.addLayout(privacy_row)
        self.nav_privacy_hint = QLabel(self.tr("Your files never leave this device."))
        self.nav_privacy_hint.setObjectName("privacyHint")
        self.nav_privacy_hint.setWordWrap(True)
        self.nav_privacy_hint.setContentsMargins(8, 0, 4, 8)
        layout.addWidget(self.nav_privacy_hint)

        self.nav_locale_combo = QComboBox()
        self.nav_locale_combo.setObjectName("navLocale")
        preference = _gui_locale_preference()
        selected = 0
        for index, (code, _label) in enumerate(_offered_gui_locales()):
            self.nav_locale_combo.addItem(self._gui_locale_label(code), code)
            if code == preference:
                selected = index
        self.nav_locale_combo.setCurrentIndex(selected)
        self.nav_locale_combo.setAccessibleName(self.tr("Application language"))
        self.nav_locale_combo.setToolTip(self.tr("Choose a language; restart to apply a change"))
        self.nav_locale_combo.currentIndexChanged.connect(
            lambda index: self._select_gui_locale(
                str(self.nav_locale_combo.itemData(index) or "system")
            )
        )
        layout.addWidget(self.nav_locale_combo)
        return rail

    def _new_workspace_page(self, title: str, subtitle: str):
        page = QWidget()
        page.setObjectName("workspacePage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(16, 14, 16, 10)
        page_layout.setSpacing(10)

        header = QFrame()
        header.setObjectName("pageHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 2)
        header_layout.setSpacing(10)
        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("pageTitle")
        subtitle_label = QLabel(subtitle)
        subtitle_label.setObjectName("pageSubtitle")
        subtitle_label.setWordWrap(True)
        copy.addWidget(title_label)
        copy.addWidget(subtitle_label)
        header_layout.addLayout(copy, 1)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        header_layout.addLayout(actions)
        command_button = QPushButton(self.tr("Search commands"))
        command_button.setObjectName("commandSearch")
        command_button.setIcon(_create_line_icon("scan"))
        command_button.clicked.connect(self._open_command_palette)
        header_layout.addWidget(command_button)
        page_layout.addWidget(header)

        scroll = QScrollArea()
        scroll.setAccessibleName(title)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        body = QWidget()
        body.setObjectName("workspaceBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 6, 0)
        body_layout.setSpacing(10)
        scroll.setWidget(body)
        page_layout.addWidget(scroll, 1)
        return page, body_layout, actions

    def _make_metric_card(self, label: str, value: str, icon_name: str, tone: str = ""):
        card = QFrame()
        card.setObjectName("metricCard")
        if tone:
            card.setProperty("tone", tone)
        card.setAccessibleName(label)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(12)
        icon = QLabel()
        icon.setPixmap(_create_line_icon(icon_name, CAT.get(tone, CAT["lavender"]), 30).pixmap(QSize(30, 30)))
        icon.setFixedSize(34, 34)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon)
        copy = QVBoxLayout()
        copy.setSpacing(1)
        label_widget = QLabel(label)
        label_widget.setObjectName("metricLabel")
        value_widget = QLabel(value)
        value_widget.setObjectName("metricValue")
        copy.addWidget(label_widget)
        copy.addWidget(value_widget)
        layout.addLayout(copy, 1)
        card._metric_value = value_widget
        card._metric_label = label
        return card

    def _set_metric_card(self, card: QFrame, value: str, tone: str | None = None):
        card._metric_value.setText(value)
        card.setAccessibleDescription(self.tr("{}: {}").format(card._metric_label, value))
        if tone is not None:
            card.setProperty("tone", tone)
            _refresh_widget_style(card)

    def _make_card_header(self, title: str, subtitle: str = ""):
        wrapper = QWidget()
        wrapper.setObjectName("cardHeader")
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("cardTitle")
        layout.addWidget(title_label)
        if subtitle:
            subtitle_label = QLabel(subtitle)
            subtitle_label.setObjectName("cardSubtitle")
            subtitle_label.setWordWrap(True)
            layout.addWidget(subtitle_label)
        return wrapper

    def _status_badge(self, text: str, tone: str = "ready"):
        badge = QLabel(text)
        badge.setObjectName("statusBadge")
        badge.setProperty("tone", tone)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return badge

    def _add_detail_row(self, grid: QGridLayout, row: int, label: str):
        key = QLabel(label)
        key.setObjectName("detailKey")
        value = QLabel("—")
        value.setObjectName("detailValue")
        value.setWordWrap(True)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        grid.addWidget(key, row, 0)
        grid.addWidget(value, row, 1)
        return value

    def _build_management_pages(self):
        builders = (
            ("history", self._build_history_page),
            ("watch", self._build_watch_page),
            ("plugins", self._build_plugins_page),
            ("tools", self._build_tools_page),
        )
        for key, builder in builders:
            page = builder()
            self._page_widgets[key] = page
            self.page_stack.addWidget(page)

    def _select_workspace_page(self, key: str):
        page = getattr(self, "_page_widgets", {}).get(key)
        if page is None:
            return
        self.page_stack.setCurrentWidget(page)
        self._active_workspace_page = key
        for nav_key, button in self._nav_buttons.items():
            button.setProperty("active", nav_key == key)
            _refresh_widget_style(button)
        if key == "history":
            self._refresh_history_page()
        elif key == "watch":
            self._refresh_watch_page()
        elif key == "plugins":
            self._refresh_plugins_page()
        elif key == "tools":
            self._refresh_tools_page()
        else:
            self._sync_responsive_layout()

    def _build_history_page(self) -> QWidget:
        page, body, actions = self._new_workspace_page(
            self.tr("Batch history"),
            self.tr("Private, redacted summaries stored only on this device"),
        )
        refresh = QPushButton(self.tr("Refresh"))
        refresh.setObjectName("secondaryBtn")
        refresh.setIcon(_create_line_icon("refresh"))
        refresh.clicked.connect(self._refresh_history_page)
        actions.addWidget(refresh)

        metrics = QGridLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setHorizontalSpacing(10)
        metrics.setVerticalSpacing(10)
        self.history_batches_metric = self._make_metric_card(
            self.tr("Completed batches"), "0", "check"
        )
        self.history_images_metric = self._make_metric_card(
            self.tr("Images converted"), "0", "similar"
        )
        self.history_saved_metric = self._make_metric_card(
            self.tr("Space saved"), "0 B", "file-manager"
        )
        self.history_review_metric = self._make_metric_card(
            self.tr("Needs review"), "0", "history", "warning"
        )
        for column, card in enumerate((
            self.history_batches_metric,
            self.history_images_metric,
            self.history_saved_metric,
            self.history_review_metric,
        )):
            metrics.addWidget(card, 0, column)
            metrics.setColumnStretch(column, 1)
        body.addLayout(metrics)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setObjectName("historyPageSplitter")

        recent_card = QFrame()
        recent_card.setObjectName("workspaceCard")
        recent_layout = QVBoxLayout(recent_card)
        recent_layout.setContentsMargins(14, 14, 14, 12)
        recent_layout.setSpacing(10)
        recent_layout.addWidget(self._make_card_header(
            self.tr("Recent batches"),
            self.tr("Select a batch to inspect its recipe and redacted artifacts."),
        ))
        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.history_result_filter = QComboBox()
        self.history_result_filter.addItem(self.tr("All results"), "all")
        self.history_result_filter.addItem(self.tr("Completed"), "completed")
        self.history_result_filter.addItem(self.tr("Needs review"), "review")
        self.history_surface_filter = QComboBox()
        self.history_surface_filter.addItem(self.tr("All surfaces"), "all")
        self.history_surface_filter.addItem(self.tr("Desktop app"), "gui")
        self.history_surface_filter.addItem("CLI", "cli")
        self.history_surface_filter.addItem(self.tr("Watch folder"), "watch")
        self.history_time_filter = QComboBox()
        self.history_time_filter.addItem(self.tr("All time"), "all")
        for combo, name in (
            (self.history_result_filter, self.tr("Filter history by result")),
            (self.history_surface_filter, self.tr("Filter history by where it ran")),
            (self.history_time_filter, self.tr("Filter history by time")),
        ):
            combo.setAccessibleName(name)
        filters.addWidget(self.history_result_filter)
        filters.addWidget(self.history_surface_filter)
        filters.addStretch(1)
        filters.addWidget(self.history_time_filter)
        recent_layout.addLayout(filters)
        self.history_result_filter.currentIndexChanged.connect(self._refresh_history_page)
        self.history_surface_filter.currentIndexChanged.connect(self._refresh_history_page)

        self.history_page_table = QTableWidget(0, 5)
        self.history_page_table.setHorizontalHeaderLabels([
            self.tr("Started"), self.tr("Surface"), self.tr("Preset"),
            self.tr("Result"), self.tr("Size change"),
        ])
        self.history_page_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.history_page_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.history_page_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.history_page_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.history_page_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.history_page_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.history_page_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.history_page_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history_page_table.setAlternatingRowColors(True)
        self.history_page_table.verticalHeader().setVisible(False)
        self.history_page_table.itemSelectionChanged.connect(self._update_history_detail)
        self.history_page_table.setAccessibleName(self.tr("Recent batch history"))
        recent_layout.addWidget(self.history_page_table, 1)

        history_actions = QHBoxLayout()
        history_actions.setSpacing(8)
        export_btn = QPushButton(self.tr("Export history CSV"))
        export_btn.setObjectName("secondaryBtn")
        export_btn.setIcon(_create_line_icon("export"))
        export_btn.clicked.connect(self._export_history_csv)
        support_btn = QPushButton(self.tr("Export support bundle"))
        support_btn.setObjectName("secondaryBtn")
        support_btn.setIcon(_create_line_icon("export"))
        support_btn.clicked.connect(self._export_support_bundle)
        clear_btn = QPushButton(self.tr("Clear local history"))
        clear_btn.setObjectName("dangerBtn")
        clear_btn.setIcon(_create_line_icon("trash", CAT["red"]))
        clear_btn.clicked.connect(self._clear_history_from_page)
        history_actions.addWidget(export_btn)
        history_actions.addWidget(support_btn)
        history_actions.addStretch(1)
        history_actions.addWidget(clear_btn)
        recent_layout.addLayout(history_actions)
        privacy = QLabel(self.tr("ⓘ  Source paths are never stored in history."))
        privacy.setObjectName("cardSubtitle")
        recent_layout.addWidget(privacy)
        split.addWidget(recent_card)

        detail_card = QFrame()
        detail_card.setObjectName("detailCard")
        detail_layout = QVBoxLayout(detail_card)
        detail_layout.setContentsMargins(16, 14, 16, 14)
        detail_layout.setSpacing(10)
        detail_header = QHBoxLayout()
        detail_header.addWidget(self._make_card_header(self.tr("Batch details")))
        detail_header.addStretch(1)
        self.history_detail_badge = self._status_badge(self.tr("No selection"))
        detail_header.addWidget(self.history_detail_badge)
        detail_layout.addLayout(detail_header)
        detail_grid = QGridLayout()
        detail_grid.setHorizontalSpacing(16)
        detail_grid.setVerticalSpacing(9)
        detail_grid.setColumnStretch(1, 1)
        self.history_detail_values = {}
        detail_specs = (
            ("started", self.tr("Started")),
            ("surface", self.tr("Surface")),
            ("preset", self.tr("Preset")),
            ("duration", self.tr("Duration")),
            ("format", self.tr("Format")),
            ("quality", self.tr("Quality")),
            ("workers", self.tr("Workers")),
            ("metadata", self.tr("Metadata")),
            ("size", self.tr("Size change")),
            ("artifacts", self.tr("Artifacts")),
        )
        for row, (key, label) in enumerate(detail_specs):
            self.history_detail_values[key] = self._add_detail_row(detail_grid, row, label)
        detail_layout.addLayout(detail_grid)
        detail_layout.addStretch(1)
        self.history_open_output_btn = QPushButton(self.tr("Open output folder"))
        self.history_open_output_btn.setObjectName("primaryBtn")
        self.history_open_output_btn.setIcon(_create_line_icon("folder", CAT["crust"]))
        self.history_open_output_btn.clicked.connect(self._open_output)
        self.history_open_output_btn.setEnabled(False)
        detail_layout.addWidget(self.history_open_output_btn)
        split.addWidget(detail_card)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 1)
        split.setSizes([780, 390])
        body.addWidget(split, 1)
        self._history_records = []
        self._history_filtered = []
        return page

    def _refresh_history_page(self, *_args):
        if not hasattr(self, "history_page_table"):
            return
        records = list(reversed(_load_batch_history()))
        self._history_records = records
        result_filter = self.history_result_filter.currentData() or "all"
        surface_filter = self.history_surface_filter.currentData() or "all"
        filtered = []
        for record in records:
            counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            failed = _safe_history_int(counts.get("failed", counts.get("failure_count", 0)))
            if result_filter == "completed" and failed:
                continue
            if result_filter == "review" and not failed:
                continue
            if surface_filter != "all" and str(record.get("surface", "")) != surface_filter:
                continue
            filtered.append(record)
        self._history_filtered = filtered
        self.history_page_table.setRowCount(len(filtered))
        for row, record in enumerate(filtered):
            counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            byte_info = record.get("bytes") if isinstance(record.get("bytes"), dict) else {}
            converted = _safe_history_int(counts.get("converted", 0))
            skipped = _safe_history_int(counts.get("skipped", 0))
            failed = _safe_history_int(counts.get("failed", counts.get("failure_count", 0)))
            result_bits = [self.tr("{} converted").format(converted)]
            if skipped:
                result_bits.append(self.tr("{} skipped").format(skipped))
            if failed:
                result_bits.append(self.tr("{} failed").format(failed))
            started = str(record.get("timestamp", "")).replace("T", " ").replace("+00:00", " UTC")
            surface = {
                "gui": self.tr("Desktop app"),
                "cli": "CLI",
                "watch": self.tr("Watch folder"),
            }.get(str(record.get("surface", "")), str(record.get("surface", "—")))
            before = _safe_history_int(byte_info.get("before", 0))
            after = _safe_history_int(byte_info.get("after", 0))
            values = (
                started,
                surface,
                str(record.get("preset") or self.tr("Manual")),
                ", ".join(result_bits),
                f"{_fmt_size(before)} → {_fmt_size(after)}",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if column == 3 and failed:
                    item.setForeground(QColor(CAT["red"]))
                self.history_page_table.setItem(row, column, item)

        total_images = 0
        total_saved = 0
        needs_review = 0
        for record in records:
            counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            bytes_info = record.get("bytes") if isinstance(record.get("bytes"), dict) else {}
            total_images += _safe_history_int(counts.get("converted", 0))
            before = _safe_history_int(bytes_info.get("before", 0))
            after = _safe_history_int(bytes_info.get("after", 0))
            total_saved += max(0, before - after)
            if _safe_history_int(counts.get("failed", counts.get("failure_count", 0))):
                needs_review += 1
        self._set_metric_card(self.history_batches_metric, str(len(records)))
        self._set_metric_card(self.history_images_metric, f"{total_images:,}")
        self._set_metric_card(self.history_saved_metric, _fmt_size(total_saved))
        self._set_metric_card(
            self.history_review_metric,
            str(needs_review),
            "warning" if needs_review else "",
        )
        if filtered:
            self.history_page_table.selectRow(0)
        else:
            self._update_history_detail()
        self.history_open_output_btn.setEnabled(self._last_ok_dst is not None)

    def _update_history_detail(self):
        if not hasattr(self, "history_detail_values"):
            return
        row = self.history_page_table.currentRow()
        if not (0 <= row < len(self._history_filtered)):
            for label in self.history_detail_values.values():
                label.setText("—")
            self.history_detail_badge.setText(self.tr("No selection"))
            self.history_detail_badge.setProperty("tone", "ready")
            _refresh_widget_style(self.history_detail_badge)
            return
        record = self._history_filtered[row]
        counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
        options = record.get("options") if isinstance(record.get("options"), dict) else {}
        timing = record.get("timing") if isinstance(record.get("timing"), dict) else {}
        byte_info = record.get("bytes") if isinstance(record.get("bytes"), dict) else {}
        artifacts = record.get("artifacts") if isinstance(record.get("artifacts"), dict) else {}
        failed = _safe_history_int(counts.get("failed", counts.get("failure_count", 0)))
        self.history_detail_badge.setText(self.tr("Needs review") if failed else self.tr("Completed"))
        self.history_detail_badge.setProperty("tone", "warning" if failed else "success")
        _refresh_widget_style(self.history_detail_badge)
        surface = {
            "gui": self.tr("Desktop app"), "cli": "CLI", "watch": self.tr("Watch folder"),
        }.get(str(record.get("surface", "")), str(record.get("surface", "—")))
        before = _safe_history_int(byte_info.get("before", 0))
        after = _safe_history_int(byte_info.get("after", 0))
        artifacts_text = ", ".join(
            f"{key.replace('_', ' ').title()}: {value}"
            for key, value in artifacts.items() if value
        ) or self.tr("None")
        values = {
            "started": str(record.get("timestamp", "—")).replace("T", " "),
            "surface": surface,
            "preset": str(record.get("preset") or self.tr("Manual")),
            "duration": _fmt_eta(float(timing.get("wall_seconds", 0) or 0)),
            "format": str(options.get("format", "auto")).upper(),
            "quality": str(options.get("quality", "—")),
            "workers": str(options.get("workers", "—")),
            "metadata": str(options.get("metadata_mode", "preserve")).replace("_", " ").title(),
            "size": f"{_fmt_size(before)} → {_fmt_size(after)}",
            "artifacts": artifacts_text,
        }
        for key, value in values.items():
            self.history_detail_values[key].setText(value)

    def _export_history_csv(self):
        import csv
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export Batch History"),
            "imgconverter-history.csv",
            self.tr("CSV files (*.csv);;All files (*)"),
        )
        if not path:
            return
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(["Started", "Surface", "Preset", "Converted", "Skipped", "Failed", "Bytes Before", "Bytes After"])
        for record in self._history_records:
            counts = record.get("counts") if isinstance(record.get("counts"), dict) else {}
            byte_info = record.get("bytes") if isinstance(record.get("bytes"), dict) else {}
            writer.writerow([
                record.get("timestamp", ""), record.get("surface", ""), record.get("preset", ""),
                _safe_history_int(counts.get("converted", 0)),
                _safe_history_int(counts.get("skipped", 0)),
                _safe_history_int(counts.get("failed", counts.get("failure_count", 0))),
                _safe_history_int(byte_info.get("before", 0)),
                _safe_history_int(byte_info.get("after", 0)),
            ])
        try:
            _write_text_atomic(Path(path), stream.getvalue())
            self.status_bar.showMessage(self.tr("Batch history exported."), 5000)
        except OSError as exc:
            QMessageBox.warning(self, self.tr("Export Failed"), str(exc))

    def _clear_history_from_page(self):
        if not self._history_records:
            return
        try:
            with _batch_history_lock():
                cleared, status = _read_batch_history_unlocked()
                if status in {"unsupported", "unreadable"}:
                    raise OSError(self.tr("the history file couldn't be read, so it was left as it is"))
                _write_batch_history([])
        except OSError as exc:
            QMessageBox.warning(self, self.tr("Clear Failed"), str(exc))
            return
        self._refresh_history_page()

        def undo():
            self._hide_notice("history")
            try:
                with _batch_history_lock():
                    since, _status = _read_batch_history_unlocked()
                    _write_batch_history(cleared + since)
            except OSError as exc:
                QMessageBox.warning(self, self.tr("Undo Failed"), str(exc))
            self._refresh_history_page()

        self._show_notice(
            "history",
            self.tr("Batch history cleared: {} batches.").format(len(cleared)),
            self.tr("Undo"), undo,
        )

    def _build_watch_page(self) -> QWidget:
        page, body, actions = self._new_workspace_page(
            self.tr("Watch folders"),
            self.tr("Repeatable local folder-to-folder conversion workflows"),
        )
        add_button = QPushButton(self.tr("+  Add profile"))
        add_button.setObjectName("primaryBtn")
        add_button.clicked.connect(self._manage_watch_profiles)
        actions.addWidget(add_button)

        metrics = QGridLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setHorizontalSpacing(10)
        self.watch_profiles_metric = self._make_metric_card(self.tr("Profiles"), "0", "folder")
        self.watch_last_metric = self._make_metric_card(self.tr("Last run"), self.tr("Never"), "history")
        self.watch_converted_metric = self._make_metric_card(self.tr("Converted today"), "0", "export")
        for column, card in enumerate((self.watch_profiles_metric, self.watch_last_metric, self.watch_converted_metric)):
            metrics.addWidget(card, 0, column)
            metrics.setColumnStretch(column, 1)
        body.addLayout(metrics)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setObjectName("watchPageSplitter")
        profile_card = QFrame()
        profile_card.setObjectName("workspaceCard")
        profile_layout = QVBoxLayout(profile_card)
        profile_layout.setContentsMargins(14, 14, 14, 12)
        profile_layout.setSpacing(10)
        profile_layout.addWidget(self._make_card_header(
            self.tr("Automation profiles"),
            self.tr("Saved source, output, and preset combinations that run on demand."),
        ))
        filter_row = QHBoxLayout()
        self.watch_search_edit = QLineEdit()
        self.watch_search_edit.setPlaceholderText(self.tr("Search profiles"))
        self.watch_search_edit.setClearButtonEnabled(True)
        self.watch_search_edit.setAccessibleName(self.tr("Search watch profiles"))
        self.watch_status_filter = QComboBox()
        self.watch_status_filter.setAccessibleName(self.tr("Filter watch profiles by status"))
        self.watch_status_filter.addItem(self.tr("All statuses"), "all")
        self.watch_status_filter.addItem(self.tr("Ready"), "ready")
        self.watch_status_filter.addItem(self.tr("Needs attention"), "error")
        filter_row.addWidget(self.watch_search_edit, 1)
        filter_row.addWidget(self.watch_status_filter)
        profile_layout.addLayout(filter_row)
        self.watch_search_edit.textChanged.connect(self._refresh_watch_page)
        self.watch_status_filter.currentIndexChanged.connect(self._refresh_watch_page)

        self.watch_page_table = QTableWidget(0, 4)
        self.watch_page_table.setHorizontalHeaderLabels([
            self.tr("Profile"), self.tr("Route"), self.tr("Preset"), self.tr("Status"),
        ])
        self.watch_page_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.watch_page_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.watch_page_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.watch_page_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.watch_page_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.watch_page_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.watch_page_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.watch_page_table.setAlternatingRowColors(True)
        self.watch_page_table.verticalHeader().setVisible(False)
        self.watch_page_table.itemSelectionChanged.connect(self._update_watch_detail)
        self.watch_page_table.doubleClicked.connect(lambda _index: self._manage_watch_profiles())
        self.watch_page_table.setAccessibleName(self.tr("Watch folder automation profiles"))
        profile_layout.addWidget(self.watch_page_table, 1)
        split.addWidget(profile_card)

        detail_card = QFrame()
        detail_card.setObjectName("detailCard")
        detail_layout = QVBoxLayout(detail_card)
        detail_layout.setContentsMargins(16, 14, 16, 14)
        detail_layout.setSpacing(10)
        detail_header = QHBoxLayout()
        detail_header.addWidget(self._make_card_header(self.tr("Profile details")))
        detail_header.addStretch(1)
        self.watch_detail_badge = self._status_badge(self.tr("No selection"))
        detail_header.addWidget(self.watch_detail_badge)
        detail_layout.addLayout(detail_header)
        detail_grid = QGridLayout()
        detail_grid.setHorizontalSpacing(16)
        detail_grid.setVerticalSpacing(10)
        detail_grid.setColumnStretch(1, 1)
        self.watch_detail_values = {}
        for row, (key, label) in enumerate((
            ("name", self.tr("Name")),
            ("source", self.tr("Source folder")),
            ("output", self.tr("Output folder")),
            ("preset", self.tr("Preset")),
            ("mode", self.tr("Mode")),
            ("last_run", self.tr("Last run")),
            ("last_result", self.tr("Last result")),
        )):
            self.watch_detail_values[key] = self._add_detail_row(detail_grid, row, label)
        detail_layout.addLayout(detail_grid)
        local_note = QLabel(self.tr("ⓘ  Runs happen locally; no background cloud service."))
        local_note.setObjectName("cardSubtitle")
        local_note.setWordWrap(True)
        detail_layout.addWidget(local_note)
        detail_layout.addStretch(1)
        watch_actions = QHBoxLayout()
        self.watch_remove_btn = QPushButton(self.tr("Remove profile"))
        self.watch_remove_btn.setObjectName("dangerBtn")
        self.watch_remove_btn.setIcon(_create_line_icon("trash", CAT["red"]))
        self.watch_remove_btn.clicked.connect(self._remove_watch_profile_from_page)
        self.watch_edit_btn = QPushButton(self.tr("Edit"))
        self.watch_edit_btn.setObjectName("secondaryBtn")
        self.watch_edit_btn.clicked.connect(self._manage_watch_profiles)
        self.watch_run_btn = QPushButton(self.tr("Run now"))
        self.watch_run_btn.setObjectName("primaryBtn")
        self.watch_run_btn.setIcon(_create_line_icon("play", CAT["crust"]))
        self.watch_run_btn.clicked.connect(self._run_watch_profile_from_page)
        watch_actions.addWidget(self.watch_remove_btn)
        watch_actions.addStretch(1)
        watch_actions.addWidget(self.watch_edit_btn)
        watch_actions.addWidget(self.watch_run_btn)
        detail_layout.addLayout(watch_actions)
        split.addWidget(detail_card)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 1)
        split.setSizes([760, 420])
        body.addWidget(split, 1)

        activity = QFrame()
        activity.setObjectName("workspaceCard")
        activity_layout = QVBoxLayout(activity)
        activity_layout.setContentsMargins(14, 12, 14, 12)
        activity_layout.setSpacing(8)
        activity_layout.addWidget(self._make_card_header(self.tr("Recent automation activity")))
        self.watch_activity_table = QTableWidget(0, 3)
        self.watch_activity_table.setAccessibleName(self.tr("Recent automation activity"))
        self.watch_activity_table.setHorizontalHeaderLabels([
            self.tr("Status"), self.tr("Profile"), self.tr("Last run"),
        ])
        self.watch_activity_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.watch_activity_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.watch_activity_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.watch_activity_table.verticalHeader().setVisible(False)
        self.watch_activity_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.watch_activity_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.watch_activity_table.setMaximumHeight(150)
        activity_layout.addWidget(self.watch_activity_table)
        body.addWidget(activity)
        self._watch_profiles = []
        self._watch_filtered = []
        return page

    def _refresh_watch_page(self, *_args):
        if not hasattr(self, "watch_page_table"):
            return
        profiles = _load_watch_profiles()
        self._watch_profiles = profiles
        query = self.watch_search_edit.text().strip().lower()
        status_filter = self.watch_status_filter.currentData() or "all"
        filtered = []
        for index, profile in enumerate(profiles):
            haystack = " ".join(str(profile.get(key, "")) for key in ("source", "output", "preset")).lower()
            has_error = bool(profile.get("last_error"))
            if query and query not in haystack:
                continue
            if status_filter == "ready" and has_error:
                continue
            if status_filter == "error" and not has_error:
                continue
            filtered.append((index, profile))
        self._watch_filtered = filtered
        self.watch_page_table.setRowCount(len(filtered))
        for row, (_source_index, profile) in enumerate(filtered):
            source = str(profile.get("source", ""))
            output = str(profile.get("output", ""))
            name = Path(source).name or source or self.tr("Profile")
            route = f"{source}  →  {output}"
            error = str(profile.get("last_error") or "")
            status = self.tr("Needs attention") if error else self.tr("Ready")
            values = (name, route, str(profile.get("preset", "Default")), status)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(error if column == 3 and error else value)
                if column == 3:
                    item.setForeground(QColor(CAT["red"] if error else CAT["green"]))
                self.watch_page_table.setItem(row, column, item)
        self._set_metric_card(self.watch_profiles_metric, str(len(profiles)))
        latest_runs = [str(profile.get("last_run")) for profile in profiles if profile.get("last_run")]
        latest = max(latest_runs) if latest_runs else self.tr("Never")
        self._set_metric_card(self.watch_last_metric, latest.replace("T", " ")[:16])
        converted = sum(_safe_history_int(profile.get("last_count", 0)) for profile in profiles)
        self._set_metric_card(self.watch_converted_metric, f"{converted:,}")

        recent = sorted(
            profiles,
            key=lambda profile: str(profile.get("last_run") or ""),
            reverse=True,
        )[:3]
        self.watch_activity_table.setRowCount(len(recent))
        for row, profile in enumerate(recent):
            error = str(profile.get("last_error") or "")
            status = self.tr("Needs attention") if error else (
                self.tr("Completed") if profile.get("last_run") else self.tr("Ready")
            )
            name = Path(str(profile.get("source", ""))).name or str(profile.get("source", ""))
            values = (status, name, str(profile.get("last_run") or self.tr("Never")).replace("T", " "))
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setForeground(QColor(CAT["red"] if error else CAT["green"]))
                self.watch_activity_table.setItem(row, column, item)
        if filtered:
            self.watch_page_table.selectRow(0)
        else:
            self._update_watch_detail()

    def _selected_watch_profile(self):
        row = self.watch_page_table.currentRow()
        if 0 <= row < len(self._watch_filtered):
            return self._watch_filtered[row]
        return None, None

    def _update_watch_detail(self):
        if not hasattr(self, "watch_detail_values"):
            return
        _source_index, profile = self._selected_watch_profile()
        enabled = profile is not None
        self.watch_remove_btn.setEnabled(enabled)
        self.watch_edit_btn.setEnabled(enabled)
        self.watch_run_btn.setEnabled(enabled)
        if not profile:
            for value in self.watch_detail_values.values():
                value.setText("—")
            self.watch_detail_badge.setText(self.tr("No selection"))
            self.watch_detail_badge.setProperty("tone", "ready")
            _refresh_widget_style(self.watch_detail_badge)
            return
        source = str(profile.get("source", ""))
        error = str(profile.get("last_error") or "")
        self.watch_detail_badge.setText(self.tr("Needs attention") if error else self.tr("Ready"))
        self.watch_detail_badge.setProperty("tone", "danger" if error else "success")
        _refresh_widget_style(self.watch_detail_badge)
        values = {
            "name": Path(source).name or source,
            "source": source,
            "output": str(profile.get("output", "")),
            "preset": str(profile.get("preset", "Default")),
            "mode": self.tr("Run on demand"),
            "last_run": str(profile.get("last_run") or self.tr("Never")).replace("T", " "),
            "last_result": error or self.tr("Ready to run"),
        }
        for key, value in values.items():
            self.watch_detail_values[key].setText(value)

    def _manage_watch_profiles(self, *_args):
        row, _profile = self._selected_watch_profile() if hasattr(self, "watch_page_table") else (None, None)
        dialog = WatchFolderDialog(self)
        if row is not None and 0 <= row < dialog.table.rowCount():
            dialog.table.selectRow(row)
        _exec_dialog_and_delete(dialog)
        self._refresh_watch_page()

    def _run_watch_profile_from_page(self):
        source_index, profile = self._selected_watch_profile()
        if source_index is None or profile is None:
            return
        dialog = WatchFolderDialog(self)
        if 0 <= source_index < dialog.table.rowCount():
            dialog.table.selectRow(source_index)
            QTimer.singleShot(0, dialog._run_now)
        _exec_dialog_and_delete(dialog)
        self._refresh_watch_page()

    def _remove_watch_profile_from_page(self):
        source_index, profile = self._selected_watch_profile()
        if source_index is None or profile is None:
            return
        profiles = _load_watch_profiles()
        if not 0 <= source_index < len(profiles):
            return
        removed = profiles.pop(source_index)
        if not _save_watch_profiles(profiles):
            self._show_notice("watch", self.tr("The watch profile couldn't be removed. Details are in the log."))
            return
        self._refresh_watch_page()

        def undo():
            self._hide_notice("watch")
            restored = _load_watch_profiles()
            restored.insert(min(source_index, len(restored)), removed)
            _save_watch_profiles(restored)
            self._refresh_watch_page()

        self._show_notice(
            "watch",
            self.tr("Removed watch profile: {}.").format(removed.get("source", "")),
            self.tr("Undo"), undo,
        )

    def _build_plugins_page(self) -> QWidget:
        page, body, actions = self._new_workspace_page(
            self.tr("Plugins"),
            self.tr("Review local extensions before allowing their code to run"),
        )
        refresh = QPushButton(self.tr("Refresh"))
        refresh.setObjectName("secondaryBtn")
        refresh.setIcon(_create_line_icon("refresh"))
        refresh.clicked.connect(self._refresh_plugins_page)
        actions.addWidget(refresh)
        self.plugins_page_refresh_btn = refresh

        metrics = QGridLayout()
        metrics.setContentsMargins(0, 0, 0, 0)
        metrics.setHorizontalSpacing(10)
        self.plugins_installed_metric = self._make_metric_card(self.tr("Installed"), "0", "plugins")
        self.plugins_trusted_metric = self._make_metric_card(self.tr("Trusted"), "0", "check", "success")
        self.plugins_review_metric = self._make_metric_card(self.tr("Needs review"), "0", "history", "warning")
        self.plugins_blocked_metric = self._make_metric_card(self.tr("Blocked"), "0", "cancel", "danger")
        for column, card in enumerate((
            self.plugins_installed_metric,
            self.plugins_trusted_metric,
            self.plugins_review_metric,
            self.plugins_blocked_metric,
        )):
            metrics.addWidget(card, 0, column)
            metrics.setColumnStretch(column, 1)
        body.addLayout(metrics)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setObjectName("pluginsPageSplitter")
        inventory_card = QFrame()
        inventory_card.setObjectName("workspaceCard")
        inventory_layout = QVBoxLayout(inventory_card)
        inventory_layout.setContentsMargins(14, 14, 14, 12)
        inventory_layout.setSpacing(10)
        inventory_layout.addWidget(self._make_card_header(
            self.tr("Installed plugins"),
            self.tr("Only an exact trusted file hash is allowed to run."),
        ))
        filter_row = QHBoxLayout()
        self.plugins_status_filter = QComboBox()
        self.plugins_status_filter.setAccessibleName(self.tr("Filter plugins by status"))
        self.plugins_status_filter.addItem(self.tr("All statuses"), "all")
        self.plugins_status_filter.addItem(self.tr("Trusted"), "trusted")
        self.plugins_status_filter.addItem(self.tr("Needs review"), "review")
        self.plugins_status_filter.addItem(self.tr("Blocked"), "blocked")
        self.plugins_search_edit = QLineEdit()
        self.plugins_search_edit.setPlaceholderText(self.tr("Search plugins"))
        self.plugins_search_edit.setAccessibleName(self.tr("Search plugins"))
        self.plugins_search_edit.setClearButtonEnabled(True)
        filter_row.addWidget(self.plugins_status_filter)
        filter_row.addWidget(self.plugins_search_edit, 1)
        inventory_layout.addLayout(filter_row)
        self.plugins_status_filter.currentIndexChanged.connect(self._apply_plugins_page_filter)
        self.plugins_search_edit.textChanged.connect(self._apply_plugins_page_filter)

        self.plugins_page_table = QTableWidget(0, 4)
        self.plugins_page_table.setHorizontalHeaderLabels([
            self.tr("Plugin"), self.tr("Origin"), self.tr("Status"), self.tr("Contract"),
        ])
        self.plugins_page_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.plugins_page_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.plugins_page_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.plugins_page_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.plugins_page_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.plugins_page_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.plugins_page_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.plugins_page_table.setAlternatingRowColors(True)
        self.plugins_page_table.verticalHeader().setVisible(False)
        self.plugins_page_table.itemSelectionChanged.connect(self._update_plugin_page_detail)
        self.plugins_page_table.setAccessibleName(self.tr("Installed plugin trust inventory"))
        inventory_layout.addWidget(self.plugins_page_table, 1)
        split.addWidget(inventory_card)

        review_card = QFrame()
        review_card.setObjectName("detailCard")
        review_layout = QVBoxLayout(review_card)
        review_layout.setContentsMargins(16, 14, 16, 14)
        review_layout.setSpacing(10)
        review_header = QHBoxLayout()
        review_header.addWidget(self._make_card_header(self.tr("Trust review")))
        review_header.addStretch(1)
        self.plugins_detail_badge = self._status_badge(self.tr("Not loaded"))
        review_header.addWidget(self.plugins_detail_badge)
        review_layout.addLayout(review_header)
        self.plugins_detail_name = QLabel(self.tr("Select a plugin"))
        self.plugins_detail_name.setObjectName("cardTitle")
        review_layout.addWidget(self.plugins_detail_name)
        detail_grid = QGridLayout()
        detail_grid.setHorizontalSpacing(16)
        detail_grid.setVerticalSpacing(9)
        detail_grid.setColumnStretch(1, 1)
        self.plugins_detail_values = {}
        for row, (key, label) in enumerate((
            ("source", self.tr("Source")),
            ("sha", "SHA-256"),
            ("contract", self.tr("Contract")),
            ("capabilities", self.tr("Capabilities")),
        )):
            self.plugins_detail_values[key] = self._add_detail_row(detail_grid, row, label)
        review_layout.addLayout(detail_grid)
        warning = QLabel(self.tr(
            "⚠  Trust grants this exact file hash permission to run. "
            "Any change requires review again."
        ))
        warning.setObjectName("dialogStatus")
        warning.setProperty("tone", "warning")
        warning.setWordWrap(True)
        review_layout.addWidget(warning)
        review_layout.addStretch(1)
        trust_actions = QHBoxLayout()
        self.plugins_block_btn = QPushButton(self.tr("Keep blocked"))
        self.plugins_block_btn.setObjectName("dangerBtn")
        self.plugins_block_btn.clicked.connect(self._untrust_plugin_from_page)
        self.plugins_trust_btn = QPushButton(self.tr("Trust this version"))
        self.plugins_trust_btn.setObjectName("primaryBtn")
        self.plugins_trust_btn.setIcon(_create_line_icon("check", CAT["crust"]))
        self.plugins_trust_btn.clicked.connect(self._trust_plugin_from_page)
        trust_actions.addWidget(self.plugins_block_btn)
        trust_actions.addWidget(self.plugins_trust_btn)
        review_layout.addLayout(trust_actions)
        split.addWidget(review_card)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 1)
        split.setSizes([760, 420])
        body.addWidget(split, 1)

        explainer = QFrame()
        explainer.setObjectName("workspaceCard")
        explain_layout = QHBoxLayout(explainer)
        explain_layout.setContentsMargins(16, 12, 16, 12)
        explain_layout.setSpacing(18)
        explain_layout.addWidget(self._make_card_header(
            self.tr("How plugin trust works"),
            self.tr("Plugins never run before trust is granted."),
        ))
        for number, title, description in (
            ("1", self.tr("Discover locally"), self.tr("Find extensions on this device.")),
            ("2", self.tr("Inspect capabilities"), self.tr("Review hooks, API, and network access.")),
            ("3", self.tr("Trust exact hash"), self.tr("Changes require a fresh decision.")),
        ):
            step = QFrame()
            step.setObjectName("quickStrip")
            step_layout = QHBoxLayout(step)
            step_layout.setContentsMargins(10, 8, 10, 8)
            badge = self._status_badge(number, "active")
            step_layout.addWidget(badge)
            step_layout.addWidget(self._make_card_header(title, description), 1)
            explain_layout.addWidget(step, 1)
        body.addWidget(explainer)
        self._plugin_page_rows = []
        self._plugin_page_filtered = []
        self._plugin_page_worker = None
        self._plugin_page_loaded = False
        self._update_plugin_page_detail()
        return page

    def _refresh_plugins_page(self, *_args):
        if not hasattr(self, "plugins_page_table"):
            return
        worker = self._plugin_page_worker
        if worker is not None and worker.isRunning():
            return
        self.plugins_page_refresh_btn.setEnabled(False)
        self.plugins_detail_badge.setText(self.tr("Loading"))
        self.plugins_detail_badge.setProperty("tone", "active")
        _refresh_widget_style(self.plugins_detail_badge)
        worker = _PluginTrustWorker(self)
        self._plugin_page_worker = worker
        worker.rows_ready.connect(self._apply_plugin_page_rows)
        worker.failed.connect(self._plugin_page_failed)
        worker.finished.connect(self._plugin_page_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _plugin_page_worker_finished(self):
        sender = self.sender()
        if sender is self._plugin_page_worker:
            self._plugin_page_worker = None
        if hasattr(self, "plugins_page_refresh_btn"):
            self.plugins_page_refresh_btn.setEnabled(True)

    def _plugin_page_failed(self, message: str):
        self._plugin_page_rows = []
        self._plugin_page_loaded = True
        self._apply_plugins_page_filter()
        self.plugins_detail_badge.setText(self.tr("Load failed"))
        self.plugins_detail_badge.setProperty("tone", "danger")
        self.plugins_detail_badge.setToolTip(message)
        _refresh_widget_style(self.plugins_detail_badge)

    def _apply_plugin_page_rows(self, rows: list):
        self._plugin_page_rows = list(rows)
        self._plugin_page_loaded = True
        trusted = sum(1 for row in rows if row.get("status") == "trusted")
        review = sum(1 for row in rows if row.get("status") in {"untrusted", "changed"})
        blocked = max(0, len(rows) - trusted - review)
        self._set_metric_card(self.plugins_installed_metric, str(len(rows)))
        self._set_metric_card(self.plugins_trusted_metric, str(trusted), "success" if trusted else "")
        self._set_metric_card(self.plugins_review_metric, str(review), "warning" if review else "")
        self._set_metric_card(self.plugins_blocked_metric, str(blocked), "danger" if blocked else "")
        self._apply_plugins_page_filter()

    def _plugin_contract_text(self, row: dict) -> str:
        capabilities = row.get("capabilities")
        if not isinstance(capabilities, dict):
            return self.tr("Unavailable")
        hooks = []
        for key in ("decoders", "encoders", "storage"):
            values = capabilities.get(key) or []
            if values:
                hooks.append(f"{key}: {', '.join(map(str, values))}")
        network = capabilities.get("network")
        hooks.append(self.tr("network on") if network is True else self.tr("network off") if network is False else self.tr("network unknown"))
        api_version = row.get("api_version") or "?"
        return f"API {api_version} · {' · '.join(hooks)}"

    def _apply_plugins_page_filter(self, *_args):
        if not hasattr(self, "plugins_page_table"):
            return
        query = self.plugins_search_edit.text().strip().lower()
        status_filter = self.plugins_status_filter.currentData() or "all"
        filtered = []
        for index, row in enumerate(self._plugin_page_rows):
            status = str(row.get("status", ""))
            if status_filter == "trusted" and status != "trusted":
                continue
            if status_filter == "review" and status not in {"untrusted", "changed"}:
                continue
            if status_filter == "blocked" and status in {"trusted", "untrusted", "changed"}:
                continue
            haystack = f"{row.get('name', '')} {row.get('path', '')} {self._plugin_contract_text(row)}".lower()
            if query and query not in haystack:
                continue
            filtered.append((index, row))
        self._plugin_page_filtered = filtered
        self.plugins_page_table.setRowCount(len(filtered))
        for table_row, (_source_index, row) in enumerate(filtered):
            status = str(row.get("status", ""))
            status_label = {
                "trusted": self.tr("Trusted"),
                "untrusted": self.tr("Needs review"),
                "changed": self.tr("Changed"),
                "missing": self.tr("Missing"),
                "incompatible": self.tr("Blocked"),
            }.get(status, status.replace("_", " ").title() or self.tr("Blocked"))
            path = str(row.get("path", ""))
            origin = self.tr("Package entry point") if "site-packages" in path.lower() else self.tr("Local file")
            values = (str(row.get("name", "")), origin, status_label, self._plugin_contract_text(row))
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(path if column in {0, 1} else value)
                if column == 2:
                    tone_color = CAT["green"] if status == "trusted" else CAT["yellow"] if status in {"untrusted", "changed"} else CAT["red"]
                    item.setForeground(QColor(tone_color))
                self.plugins_page_table.setItem(table_row, column, item)
        if filtered:
            self.plugins_page_table.selectRow(0)
        else:
            self._update_plugin_page_detail()

    def _selected_plugin_page_row(self):
        row = self.plugins_page_table.currentRow()
        if 0 <= row < len(self._plugin_page_filtered):
            return self._plugin_page_filtered[row][1]
        return None

    def _update_plugin_page_detail(self):
        if not hasattr(self, "plugins_detail_values"):
            return
        row = self._selected_plugin_page_row()
        if row is None:
            self.plugins_detail_name.setText(self.tr("Select a plugin"))
            for value in self.plugins_detail_values.values():
                value.setText("—")
            self.plugins_detail_badge.setText(self.tr("No plugins") if self._plugin_page_loaded else self.tr("Not loaded"))
            self.plugins_detail_badge.setProperty("tone", "ready")
            self.plugins_trust_btn.setEnabled(False)
            self.plugins_block_btn.setEnabled(False)
            _refresh_widget_style(self.plugins_detail_badge)
            return
        status = str(row.get("status", ""))
        self.plugins_detail_name.setText(str(row.get("name", self.tr("Plugin"))))
        label = {
            "trusted": self.tr("Trusted"), "untrusted": self.tr("Needs review"),
            "changed": self.tr("Changed"), "missing": self.tr("Missing"),
        }.get(status, self.tr("Blocked"))
        tone = "success" if status == "trusted" else "warning" if status in {"untrusted", "changed"} else "danger"
        self.plugins_detail_badge.setText(label)
        self.plugins_detail_badge.setProperty("tone", tone)
        _refresh_widget_style(self.plugins_detail_badge)
        capabilities = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
        capability_bits = []
        for key in ("decoders", "encoders", "storage"):
            values = capabilities.get(key) or []
            if values:
                capability_bits.append(f"{key.title()}: {', '.join(map(str, values))}")
        if capabilities.get("network") is True:
            capability_bits.append(self.tr("Network access"))
        elif capabilities:
            capability_bits.append(self.tr("Network off"))
        self.plugins_detail_values["source"].setText(str(row.get("path", "—")))
        self.plugins_detail_values["sha"].setText(str(row.get("hash_prefix") or row.get("sha256") or "—"))
        self.plugins_detail_values["contract"].setText(
            self.tr("API version {}, capability schema {}").format(
                row.get("api_version") or "?", row.get("capability_schema") or "?"
            )
        )
        self.plugins_detail_values["capabilities"].setText(", ".join(capability_bits) or self.tr("Unavailable"))
        self.plugins_trust_btn.setEnabled(status in {"untrusted", "changed"})
        self.plugins_block_btn.setEnabled(status in {"trusted", "changed", "missing"})

    def _trust_plugin_from_page(self):
        row = self._selected_plugin_page_row()
        if not row or row.get("status") == "missing":
            return
        ok, message = _trust_plugin(row.get("trust_ref") or row.get("path", ""))
        self.status_bar.showMessage(message, 7000)
        if ok:
            self._refresh_plugins_page()

    def _untrust_plugin_from_page(self):
        row = self._selected_plugin_page_row()
        if not row:
            return
        ok, message = _untrust_plugin(row.get("trust_ref") or row.get("name", ""))
        self.status_bar.showMessage(message, 7000)
        if ok:
            self._refresh_plugins_page()

    def _make_tool_card(
        self,
        title: str,
        description: str,
        badge_text: str,
        badge_tone: str,
        icon_name: str,
        action_text: str,
        callback,
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("toolCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(14)
        icon = QLabel()
        icon.setPixmap(_create_line_icon(icon_name, CAT["lavender"], 34).pixmap(QSize(34, 34)))
        icon.setFixedSize(46, 46)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon)
        copy = QVBoxLayout()
        copy.setSpacing(3)
        title_label = QLabel(title)
        title_label.setObjectName("cardTitle")
        description_label = QLabel(description)
        description_label.setObjectName("cardSubtitle")
        description_label.setWordWrap(True)
        copy.addWidget(title_label)
        copy.addWidget(description_label)
        badge = self._status_badge(badge_text, badge_tone)
        badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        copy.addWidget(badge, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(copy, 1)
        button = QPushButton(action_text)
        button.setObjectName("secondaryBtn")
        button.clicked.connect(callback)
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignBottom)
        card._status_badge = badge
        card._action_button = button
        return card

    def _build_tools_page(self) -> QWidget:
        page, body, _actions = self._new_workspace_page(
            self.tr("Tools"),
            self.tr("Local utilities, exports, and system integration"),
        )
        tools_grid = QGridLayout()
        tools_grid.setContentsMargins(0, 0, 0, 0)
        tools_grid.setHorizontalSpacing(10)
        tools_grid.setVerticalSpacing(10)
        similar_card = self._make_tool_card(
            self.tr("Find similar images"),
            self.tr("Review near-duplicate groups before conversion."),
            self.tr("Scan required"), "ready", "similar",
            self.tr("Scan a source"), self._tools_scan_source,
        )
        self.tools_shell_card = self._make_tool_card(
            self.tr("File manager integration"),
            self.tr("Add local Convert with ImgConverter actions to Explorer."),
            self.tr("Checking"), "ready", "file-manager",
            self.tr("Manage"), self._show_shell_integration_dialog,
        )
        commands_card = self._make_tool_card(
            self.tr("Command palette"),
            self.tr("Search every available action and see disabled-state reasons."),
            self.tr("Search"), "active", "scan",
            self.tr("Open commands"), self._open_command_palette,
        )
        exports_card = self._make_tool_card(
            self.tr("Diagnostics & exports"),
            self.tr("Create redacted reports for troubleshooting or automation."),
            self.tr("Privacy-safe"), "success", "export",
            self.tr("Open exports"), self._export_support_bundle,
        )
        for index, card in enumerate((similar_card, self.tools_shell_card, commands_card, exports_card)):
            tools_grid.addWidget(card, index // 2, index % 2)
            tools_grid.setColumnStretch(index % 2, 1)
        body.addLayout(tools_grid)

        update_card = QFrame()
        update_card.setObjectName("workspaceCard")
        update_layout = QVBoxLayout(update_card)
        update_layout.setContentsMargins(16, 14, 16, 14)
        update_layout.setSpacing(6)
        self.update_check_chk = QCheckBox(self.tr("Check for a new version once a day"))
        self.update_check_chk.setChecked(self._update_check_enabled())
        self.update_check_chk.toggled.connect(self._set_update_check)
        update_layout.addWidget(self.update_check_chk)
        update_note = QLabel(self.tr(
            "Off unless you turn it on. Once a day the app asks GitHub for the newest "
            "release. Nothing about you or your images is sent."
        ))
        update_note.setObjectName("dialogHint")
        update_note.setWordWrap(True)
        update_layout.addWidget(update_note)
        if notices := _third_party_notices_path():
            notices_btn = QPushButton(self.tr("Third-party licenses"))
            notices_btn.setObjectName("secondaryBtn")
            notices_btn.setAccessibleName(self.tr("Third-party licenses"))
            notices_btn.setToolTip(self.tr("The software ImgConverter includes, with each license and its source"))
            notices_btn.clicked.connect(lambda _checked=False, path=str(notices): _open_path(path))
            update_layout.addWidget(notices_btn, 0, Qt.AlignmentFlag.AlignLeft)
        body.addWidget(update_card)

        detail_split = QSplitter(Qt.Orientation.Horizontal)
        detail_split.setObjectName("toolsPageSplitter")
        shell_card = QFrame()
        shell_card.setObjectName("workspaceCard")
        shell_layout = QVBoxLayout(shell_card)
        shell_layout.setContentsMargins(16, 14, 16, 14)
        shell_layout.setSpacing(10)
        shell_header = QHBoxLayout()
        shell_header.addWidget(self._make_card_header(
            self.tr("File manager integration"),
            self.tr("Fast, local conversions from the system file manager."),
        ))
        shell_header.addStretch(1)
        self.tools_shell_status = self._status_badge(self.tr("Checking"))
        shell_header.addWidget(self.tools_shell_status)
        shell_layout.addLayout(shell_header)
        command_label = QLabel(self.tr("Context menu command preview (read-only)"))
        command_label.setObjectName("fieldLabel")
        shell_layout.addWidget(command_label)
        self.tools_shell_preview = QPlainTextEdit()
        self.tools_shell_preview.setReadOnly(True)
        self.tools_shell_preview.setMaximumHeight(82)
        self.tools_shell_preview.setAccessibleName(self.tr("File manager command preview"))
        shell_layout.addWidget(self.tools_shell_preview)
        preset_row = QHBoxLayout()
        preset_label = QLabel(self.tr("Default preset"))
        preset_label.setObjectName("fieldLabel")
        self.tools_shell_preset = QComboBox()
        self.tools_shell_preset.setAccessibleName(self.tr("Default preset for the right-click command"))
        self.tools_shell_preset.addItem(self.tr("(none)"), None)
        for preset_name in sorted(list_presets().keys()):
            self.tools_shell_preset.addItem(preset_name, preset_name)
        self.tools_shell_preset.currentIndexChanged.connect(self._refresh_tools_shell_preview)
        preset_row.addWidget(preset_label)
        preset_row.addWidget(self.tools_shell_preset, 1)
        shell_layout.addLayout(preset_row)
        shell_layout.addStretch(1)
        shell_actions = QHBoxLayout()
        uninstall = QPushButton(self.tr("Uninstall"))
        uninstall.setObjectName("dangerBtn")
        uninstall.clicked.connect(self._show_shell_integration_dialog)
        update = QPushButton(self.tr("Update integration"))
        update.setObjectName("primaryBtn")
        update.clicked.connect(self._show_shell_integration_dialog)
        shell_actions.addWidget(uninstall)
        shell_actions.addStretch(1)
        shell_actions.addWidget(update)
        shell_layout.addLayout(shell_actions)
        detail_split.addWidget(shell_card)

        preferences = QFrame()
        preferences.setObjectName("detailCard")
        preferences_layout = QVBoxLayout(preferences)
        preferences_layout.setContentsMargins(16, 14, 16, 14)
        preferences_layout.setSpacing(10)
        preferences_layout.addWidget(self._make_card_header(self.tr("Preferences")))
        language_row = QHBoxLayout()
        language_label = QLabel(self.tr("Language"))
        language_label.setObjectName("fieldLabel")
        self.tools_locale_combo = QComboBox()
        self.tools_locale_combo.setAccessibleName(self.tr("Application language"))
        locale_preference = _gui_locale_preference()
        locale_index = 0
        for index, (code, _name) in enumerate(_offered_gui_locales()):
            self.tools_locale_combo.addItem(self._gui_locale_label(code), code)
            if code == locale_preference:
                locale_index = index
        self.tools_locale_combo.setCurrentIndex(locale_index)
        self.tools_locale_combo.currentIndexChanged.connect(self._tools_locale_changed)
        language_row.addWidget(language_label)
        language_row.addWidget(self.tools_locale_combo, 1)
        preferences_layout.addLayout(language_row)
        locale_hint = QLabel(self.tr("Restart required after language changes"))
        locale_hint.setObjectName("cardSubtitle")
        preferences_layout.addWidget(locale_hint)
        self.tools_auto_open_chk = QCheckBox(self.tr("Auto-open output after conversion"))
        self.tools_auto_open_chk.toggled.connect(self.auto_open_chk.setChecked)
        preferences_layout.addWidget(self.tools_auto_open_chk)
        self.tools_recent_chk = QCheckBox(self.tr("Remember recent folders"))
        self.tools_recent_chk.setChecked(
            self.settings.value("remember_recent_folders", True) in {True, "true", "1", 1}
        )
        self.tools_recent_chk.toggled.connect(
            lambda checked: self.settings.setValue("remember_recent_folders", checked)
        )
        preferences_layout.addWidget(self.tools_recent_chk)
        separator = QFrame()
        separator.setObjectName("separator")
        preferences_layout.addWidget(separator)
        data_title = QLabel(self.tr("Data on this device"))
        data_title.setObjectName("cardTitle")
        preferences_layout.addWidget(data_title)
        for label, path in (
            (self.tr("Batch history"), BATCH_HISTORY_PATH.parent),
            (self.tr("Presets"), USER_PRESET_DIR),
            (self.tr("Plugin trust"), _plugin_trust_path().parent),
        ):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addStretch(1)
            open_button = QPushButton(self.tr("Open folder"))
            open_button.setObjectName("miniBtn")
            open_button.clicked.connect(lambda _checked=False, target=path: _open_path(target))
            row.addWidget(open_button)
            preferences_layout.addLayout(row)
        preferences_layout.addStretch(1)
        detail_split.addWidget(preferences)
        detail_split.setStretchFactor(0, 3)
        detail_split.setStretchFactor(1, 2)
        detail_split.setSizes([700, 470])
        body.addWidget(detail_split, 1)

        quick = QFrame()
        quick.setObjectName("quickStrip")
        quick_layout = QHBoxLayout(quick)
        quick_layout.setContentsMargins(14, 10, 14, 10)
        quick_layout.setSpacing(10)
        quick_title = QLabel(self.tr("Quick exports"))
        quick_title.setObjectName("cardTitle")
        quick_layout.addWidget(quick_title)
        for label, callback in (
            (self.tr("Export log"), self._export_log),
            (self.tr("Export CSV"), self._export_csv),
            (self.tr("Create support bundle"), self._export_support_bundle),
        ):
            button = QPushButton(label)
            button.setObjectName("secondaryBtn")
            button.setIcon(_create_line_icon("export"))
            button.clicked.connect(callback)
            quick_layout.addWidget(button)
        quick_layout.addStretch(1)
        clear = QPushButton(self.tr("Clear activity log"))
        clear.setObjectName("dangerBtn")
        clear.setIcon(_create_line_icon("trash", CAT["red"]))
        clear.clicked.connect(self._clear_log)
        quick_layout.addWidget(clear)
        body.addWidget(quick)
        local_note = QLabel(self.tr("ⓘ  Everything on this page runs locally."))
        local_note.setObjectName("cardSubtitle")
        body.addWidget(local_note)
        return page

    def _tools_scan_source(self):
        self._select_workspace_page("convert")
        self.src_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _tools_locale_changed(self, index: int):
        preference = str(self.tools_locale_combo.itemData(index) or "system")
        self._select_gui_locale(preference)
        nav_index = self.nav_locale_combo.findData(preference)
        if nav_index >= 0 and nav_index != self.nav_locale_combo.currentIndex():
            self.nav_locale_combo.blockSignals(True)
            self.nav_locale_combo.setCurrentIndex(nav_index)
            self.nav_locale_combo.blockSignals(False)

    def _shell_integration_installed(self) -> bool:
        system = platform.system()
        if system == "Windows":
            try:
                import winreg
                for key_path in (
                    r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter",
                    r"Software\Classes\*\shell\ImgConverter",
                ):
                    try:
                        winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ).Close()
                        return True
                    except (FileNotFoundError, OSError):
                        continue
            except (ImportError, OSError):
                return False
            return False
        if system == "Linux":
            return (Path.home() / ".local/share/applications/imgconverter.desktop").exists()
        return False

    def _refresh_tools_shell_preview(self, *_args):
        if not hasattr(self, "tools_shell_preview"):
            return
        preset_name = self.tools_shell_preset.currentData()
        preview = self.tr("Files:   {0}\nFolders: {1}").format(
            *_shell_commands(str(preset_name) if preset_name else None))
        self.tools_shell_preview.setPlainText(preview)

    def _refresh_tools_page(self):
        if not hasattr(self, "tools_shell_status"):
            return
        installed = self._shell_integration_installed()
        label = self.tr("Installed") if installed else self.tr("Not installed")
        tone = "success" if installed else "ready"
        for badge in (self.tools_shell_status, self.tools_shell_card._status_badge):
            badge.setText(label)
            badge.setProperty("tone", tone)
            _refresh_widget_style(badge)
        self.tools_auto_open_chk.blockSignals(True)
        self.tools_auto_open_chk.setChecked(self.auto_open_chk.isChecked())
        self.tools_auto_open_chk.blockSignals(False)
        preference = _gui_locale_preference()
        index = self.tools_locale_combo.findData(preference)
        if index >= 0:
            self.tools_locale_combo.blockSignals(True)
            self.tools_locale_combo.setCurrentIndex(index)
            self.tools_locale_combo.blockSignals(False)
        self._refresh_tools_shell_preview()

    def _show_shell_integration_dialog(self):
        _exec_dialog_and_delete(ShellIntegrationDialog(self))
        self._refresh_tools_page()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        self.nav_rail = self._build_navigation_rail()
        shell.addWidget(self.nav_rail)

        self.page_stack = QStackedWidget()
        self.page_stack.setObjectName("workspaceStack")
        pages = QVBoxLayout()
        pages.setContentsMargins(0, 0, 0, 0)
        pages.setSpacing(0)
        pages.addWidget(self.page_stack, 1)
        self._notice_area = QVBoxLayout()
        self._notice_area.setContentsMargins(16, 0, 16, 10)
        self._notice_area.setSpacing(6)
        self._notices: dict[str, _Notice] = {}
        pages.addLayout(self._notice_area)
        shell.addLayout(pages, 1)

        convert_page = QWidget()
        convert_page.setObjectName("workspacePage")
        self.convert_page = convert_page
        self._page_widgets = {"convert": convert_page}
        self.page_stack.addWidget(convert_page)

        root = QVBoxLayout(convert_page)
        root.setContentsMargins(16, 14, 16, 10)
        root.setSpacing(10)

        # ── Scroll area for controls ──
        scroll = QScrollArea()
        scroll.setAccessibleName(self.tr("Conversion settings"))
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll_widget = QWidget()
        scroll_layout = QVBoxLayout(scroll_widget)
        scroll_layout.setContentsMargins(0, 0, 8, 0)
        scroll_layout.setSpacing(10)
        scroll.setWidget(scroll_widget)
        self._convert_viewport = scroll.viewport()
        self._convert_viewport.installEventFilter(self)
        # Size hints settle when the style is applied and when text changes.
        self._convert_body = scroll_widget
        scroll_widget.installEventFilter(self)

        # ── Header ──
        header = QFrame()
        header.setObjectName("pageHeader")
        hdr = QHBoxLayout(header)
        hdr.setContentsMargins(0, 0, 0, 2)
        hdr.setSpacing(12)

        title_block = QVBoxLayout()
        title_block.setContentsMargins(0, 0, 0, 0)
        title_block.setSpacing(2)
        title = QLabel(self.tr("Convert images"))
        title.setObjectName("pageTitle")
        desc = QLabel(self.tr("Build a local batch recipe, scan, then convert"))
        desc.setObjectName("pageSubtitle")
        desc.setWordWrap(True)
        title_block.addWidget(title)
        title_block.addWidget(desc)
        hdr.addLayout(title_block, 1)

        self.workflow_state = QLabel(self.tr("Ready to scan"))
        self.workflow_state.setObjectName("workflowState")
        self.workflow_state.setProperty("tone", "ready")
        self.workflow_state.setMinimumWidth(130)
        self.workflow_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.workflow_state.setAccessibleName(self.tr("Workflow status"))
        self.workflow_state.setAccessibleDescription(self.tr("Current batch workflow state"))
        hdr.addWidget(self.workflow_state)
        self._header_tools = QHBoxLayout()
        self._header_tools.setContentsMargins(0, 0, 0, 0)
        self._header_tools.setSpacing(4)
        hdr.addLayout(self._header_tools)

        self.command_search_btn = QPushButton(self.tr("Search commands"))
        self.command_search_btn.setObjectName("commandSearch")
        self.command_search_btn.setIcon(_create_line_icon("scan"))
        self.command_search_btn.setToolTip(self.tr("Open the command palette"))
        self.command_search_btn.clicked.connect(self._open_command_palette)
        self._header_tools.addWidget(self.command_search_btn)
        root.addWidget(header)

        # ── Source / Output ──
        io_group = QGroupBox(self.tr("1  Source"))
        io_group.setObjectName("workflowCard")
        io_grid = QGridLayout(io_group)
        io_grid.setHorizontalSpacing(10)
        io_grid.setVerticalSpacing(10)
        io_grid.setColumnStretch(1, 1)

        drop_zone = QFrame()
        drop_zone.setObjectName("dropZone")
        self.drop_zone = drop_zone
        drop_layout = QHBoxLayout(drop_zone)
        drop_layout.setContentsMargins(16, 12, 16, 12)
        drop_layout.setSpacing(10)
        drop_icon = QLabel()
        drop_icon.setObjectName("dropZoneIcon")
        drop_icon.setPixmap(_create_line_icon("folder", CAT["blue"], 28).pixmap(QSize(28, 28)))
        drop_icon.setFixedSize(32, 32)
        drop_icon.setAccessibleName(self.tr("Source drop area"))
        drop_layout.addWidget(drop_icon)
        drop_copy = QVBoxLayout()
        drop_copy.setSpacing(1)
        drop_title = QLabel(self.tr("Drop images or choose a folder"))
        drop_title.setObjectName("dropZoneTitle")
        drop_hint = QLabel(self.tr("Folders and individual images are supported"))
        drop_hint.setObjectName("dimLabel")
        drop_copy.addWidget(drop_title)
        drop_copy.addWidget(drop_hint)
        drop_layout.addLayout(drop_copy, 1)
        io_grid.addWidget(drop_zone, 0, 0, 1, 3)

        source_label = QLabel(self.tr("Source folder"))
        source_label.setObjectName("fieldLabel")
        self.src_edit = QLineEdit()
        self.src_edit.setPlaceholderText(self.tr("Choose a source folder"))
        self.src_edit.setMinimumWidth(120)
        self.src_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.src_edit.textChanged.connect(self._on_source_text_changed)
        io_grid.addWidget(self.src_edit, 1, 1)
        self.src_btn = QPushButton(self.tr("Choose folder"))
        self.src_btn.setMinimumWidth(112)
        self.src_btn.setIcon(_create_line_icon("folder"))
        self.src_btn.clicked.connect(self._browse_source)
        io_grid.addWidget(self.src_btn, 1, 2)

        self.recent_btn = QToolButton()
        self.recent_btn.setArrowType(Qt.ArrowType.DownArrow)
        self.recent_btn.setText(self.tr("Recent"))
        self.recent_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.recent_btn.setToolTip(self.tr("Open a recent source folder"))
        self._recent_menu = QMenu(self)
        self.recent_btn.setMenu(self._recent_menu)
        self.recent_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._recent_menu.aboutToShow.connect(self._populate_recent_menu)
        source_label_row = QHBoxLayout()
        source_label_row.setContentsMargins(0, 0, 0, 0)
        source_label_row.setSpacing(6)
        source_label_row.addWidget(source_label)
        source_label_row.addWidget(self.recent_btn)
        source_label_row.addStretch()
        io_grid.addLayout(source_label_row, 1, 0)

        output_label = QLabel(self.tr("Output folder"))
        output_label.setObjectName("fieldLabel")
        io_grid.addWidget(output_label, 2, 0)
        self.dst_edit = QLineEdit()
        self.dst_edit.setPlaceholderText(self.tr("Default: source/converted"))
        self.dst_edit.setMinimumWidth(120)
        self.dst_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.dst_edit.textChanged.connect(lambda _text: self._clear_line_error(self.dst_edit))
        io_grid.addWidget(self.dst_edit, 2, 1)
        self.dst_btn = QPushButton(self.tr("Browse"))
        self.dst_btn.setMinimumWidth(96)
        self.dst_btn.setIcon(_create_line_icon("folder"))
        self.dst_btn.clicked.connect(self._browse_output)
        io_grid.addWidget(self.dst_btn, 2, 2)

        self.recursive_chk = QCheckBox(self.tr("Scan subdirectories"))
        self.recursive_chk.setChecked(True)

        self.structure_chk = QCheckBox(self.tr("Preserve folder structure in output"))
        self.structure_chk.setChecked(True)

        io_options = QHBoxLayout()
        io_options.setContentsMargins(0, 0, 0, 0)
        io_options.setSpacing(18)
        io_options.addWidget(self.recursive_chk)
        io_options.addWidget(self.structure_chk)
        io_options.addStretch()
        io_grid.addLayout(io_options, 3, 1, 1, 2)

        self.inplace_chk = QCheckBox(self.tr("Convert in place after verified output"))
        self.inplace_chk.setChecked(False)
        self.inplace_chk.setToolTip(self.tr(
            "Writes each converted file next to the source, then moves the source to the {} once the output has been checked."
        ).format(TRASH_NAME))
        self.inplace_chk.toggled.connect(self._on_inplace_toggled)
        io_grid.addWidget(self.inplace_chk, 4, 1, 1, 2)

        scroll_layout.addWidget(io_group)

        # ── Input Format Filter ──
        filter_group = QGroupBox(self.tr("Input formats"))
        filter_layout = QGridLayout(filter_group)
        filter_layout.setHorizontalSpacing(8)
        filter_layout.setVerticalSpacing(7)

        self._format_filters: dict[str, QCheckBox] = {}
        col = 0
        row = 0
        for name, (exts, available) in get_format_families().items():
            chk = QCheckBox(self.tr(name))
            chk.setProperty("decoderAvailable", available)
            chk.setChecked(available)
            chk.setEnabled(available)
            if not available:
                chk.setToolTip(self.tr("{} decoder not installed").format(name))
                chk.setStyleSheet(f"color: {CAT['overlay0']};")
            self._format_filters[name] = chk
            filter_layout.addWidget(chk, row, col)
            col += 1
            if col > 4:
                col = 0
                row += 1

        for c in range(5):
            filter_layout.setColumnStretch(c, 1)

        self.filter_toggle = QToolButton()
        self.filter_toggle.setObjectName("advancedToggle")
        self.filter_toggle.setCheckable(True)
        self.filter_toggle.setChecked(False)
        self.filter_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.filter_toggle.setText(self.tr("Show input format filters    All common image formats"))
        self.filter_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.filter_toggle.setToolTip(self.tr("Show or hide input format family filters"))
        self.filter_toggle.toggled.connect(self._toggle_filters)
        self.filter_group = filter_group
        self.filter_group.setVisible(False)
        scroll_layout.addWidget(self.filter_toggle)
        scroll_layout.addWidget(filter_group)

        # ── Conversion Options ──
        opt_group = QGroupBox(self.tr("2  Output recipe"))
        opt_group.setObjectName("workflowCard")
        opt_grid = QGridLayout(opt_group)
        opt_grid.setHorizontalSpacing(10)
        opt_grid.setVerticalSpacing(10)
        opt_grid.setColumnStretch(0, 0)
        opt_grid.setColumnStretch(1, 1)
        opt_grid.setColumnStretch(2, 0)
        opt_grid.setColumnStretch(3, 1)

        format_label = QLabel(self.tr("Format"))
        format_label.setObjectName("fieldLabel")
        opt_grid.addWidget(format_label, 0, 0)
        self.fmt_combo = QComboBox()
        self.fmt_combo.setMinimumWidth(120)
        self.fmt_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._fmt_values = ["auto", "jpeg", "png", "webp", "avif", "tiff", "jxl"]
        fmt_labels = [
            self.tr("Auto (JPEG or PNG)"),
            "JPEG", "PNG", "WebP", "AVIF", "TIFF", "JPEG XL"
        ]
        if _htj2k_codec() is not None:
            self._fmt_values.append("htj2k")
            fmt_labels.append("HTJ2K")
        first_plugin = len(self._fmt_values)
        for plugin_fmt in sorted(PLUGIN_ENCODERS):
            self._fmt_values.append(plugin_fmt)
            fmt_labels.append(self.tr("Plugin: {}").format(plugin_fmt))
        self.fmt_combo.addItems(fmt_labels)
        self.fmt_combo.setItemData(0, self.tr("JPEG for photos, PNG when transparency exists"), Qt.ItemDataRole.ToolTipRole)
        self.fmt_combo.setItemData(1, self.tr("Best for photographs, lossy compression"), Qt.ItemDataRole.ToolTipRole)
        self.fmt_combo.setItemData(2, self.tr("Lossless, supports transparency"), Qt.ItemDataRole.ToolTipRole)
        self.fmt_combo.setItemData(3, self.tr("Modern format, smaller files"), Qt.ItemDataRole.ToolTipRole)
        self.fmt_combo.setItemData(4, self.tr("Next-gen AV1 codec, best compression ratio"), Qt.ItemDataRole.ToolTipRole)
        self.fmt_combo.setItemData(5, self.tr("Lossless, professional workflows"), Qt.ItemDataRole.ToolTipRole)
        if HAS_JXL:
            self.fmt_combo.setItemData(6, self.tr("Next-gen JPEG replacement. Safari 17+, Chrome 155+ and Firefox 158+ show it"), Qt.ItemDataRole.ToolTipRole)
        else:
            model = self.fmt_combo.model()
            model.item(6).setEnabled(False)
            self.fmt_combo.setItemData(6, self.tr("Requires pillow-jxl-plugin (pip install pillow-jxl-plugin)"), Qt.ItemDataRole.ToolTipRole)
        if "htj2k" in self._fmt_values:
            self.fmt_combo.setItemData(
                self._fmt_values.index("htj2k"),
                self.tr("High-Throughput JPEG 2000 for DICOM and cinema work. Quality 100 is lossless. "
                        "Keeps no metadata"),
                Qt.ItemDataRole.ToolTipRole)
        for idx, plugin_fmt in enumerate(self._fmt_values[first_plugin:], start=first_plugin):
            encoder = PLUGIN_ENCODERS[plugin_fmt]
            self.fmt_combo.setItemData(
                idx,
                f"Registered by trusted plugin, writes {getattr(encoder, 'extension', '')}",
                Qt.ItemDataRole.ToolTipRole,
            )
        opt_grid.addWidget(self.fmt_combo, 0, 1, 1, 2)

        self._preset_btn = QToolButton()
        self._preset_btn.setText(self.tr("Presets..."))
        self._preset_btn.setArrowType(Qt.ArrowType.DownArrow)
        self._preset_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._preset_btn.setObjectName("menuButton")
        self._preset_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._preset_btn.setToolTip(self.tr("Apply a conversion preset"))
        self._preset_menu = QMenu(self)
        self._preset_menu.aboutToShow.connect(self._populate_preset_menu)
        self._preset_btn.setMenu(self._preset_menu)
        opt_grid.addWidget(self._preset_btn, 0, 3)

        self.quality_desc_label = QLabel(self.tr("Quality"))
        self.quality_desc_label.setObjectName("fieldLabel")
        opt_grid.addWidget(self.quality_desc_label, 1, 0)
        self.quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.quality_slider.setRange(50, 100)
        self.quality_slider.setValue(92)
        self.quality_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.quality_slider.setTickInterval(5)
        opt_grid.addWidget(self.quality_slider, 1, 1, 1, 2)
        self.quality_label = QLabel("92")
        self.quality_label.setStyleSheet(f"color: {CAT['blue']}; font-weight: 700; min-width: 30px;")
        self.quality_slider.valueChanged.connect(lambda v: self.quality_label.setText(str(v)))
        opt_grid.addWidget(self.quality_label, 1, 3)

        workers_label = QLabel(self.tr("Workers"))
        workers_label.setObjectName("fieldLabel")
        opt_grid.addWidget(workers_label, 2, 0)
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 32)
        cpu_count = os.cpu_count() or 4
        self.workers_spin.setValue(min(cpu_count, 8))
        opt_grid.addWidget(self.workers_spin, 2, 1)

        meta_label = QLabel(self.tr("Metadata"))
        meta_label.setObjectName("fieldLabel")
        opt_grid.addWidget(meta_label, 2, 2)
        self.meta_combo = QComboBox()
        self.meta_combo.addItems([
            self.tr("Preserve all"),
            self.tr("Strip GPS only"),
            self.tr("Strip GPS + device info"),
            self.tr("Strip all"),
        ])
        self.meta_combo.setToolTip(
            self.tr("Preserve all: keep EXIF/ICC/XMP intact\n"
            "Strip GPS only: remove location data, keep copyright and color\n"
            "Strip GPS + device info: remove location + camera make/model/serial\n"
            "Strip all: remove all EXIF, ICC, and XMP metadata")
        )
        self.meta_combo.setAccessibleName(self.tr("Metadata handling"))
        self.meta_combo.setAccessibleDescription(
            self.tr("Choose which metadata fields to preserve or strip during conversion")
        )
        opt_grid.addWidget(self.meta_combo, 2, 3)

        self.meta_chk = QCheckBox(self.tr("Preserve metadata"))
        self.meta_chk.setVisible(False)
        self.strip_meta_chk = QCheckBox(self.tr("Strip all metadata"))
        self.strip_meta_chk.setVisible(False)

        self.skip_existing_chk = QCheckBox(self.tr("Skip files that already have output"))
        self.skip_existing_chk.setChecked(False)
        self.skip_existing_chk.setToolTip(self.tr("Resume interrupted batches — skip files where output already exists"))
        opt_grid.addWidget(self.skip_existing_chk, 3, 0, 1, 2)

        self.progressive_jpeg_chk = QCheckBox(self.tr("Progressive JPEG"))
        self.progressive_jpeg_chk.setChecked(False)
        self.progressive_jpeg_chk.setToolTip(self.tr("Save JPEGs as progressive (loads top-to-bottom in browsers)"))
        opt_grid.addWidget(self.progressive_jpeg_chk, 3, 2)

        self.lossless_webp_chk = QCheckBox(self.tr("Lossless WebP"))
        self.lossless_webp_chk.setChecked(False)
        self.lossless_webp_chk.setToolTip(self.tr("Save WebP files in lossless mode (larger files, no quality loss)"))
        opt_grid.addWidget(self.lossless_webp_chk, 3, 3)

        # ── Resize ──
        self.resize_chk = QCheckBox(self.tr("Resize"))
        self.resize_chk.setChecked(False)
        self.resize_chk.toggled.connect(self._on_resize_toggled)
        opt_grid.addWidget(self.resize_chk, 4, 0)

        self.resize_combo = QComboBox()
        self.resize_combo.setMinimumWidth(100)
        self.resize_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.resize_combo.addItems([self.tr("Max dimension"), self.tr("Scale")])
        self.resize_combo.setEnabled(False)
        self.resize_combo.currentIndexChanged.connect(self._on_resize_mode_changed)
        opt_grid.addWidget(self.resize_combo, 4, 1)

        self.resize_spin = QSpinBox()
        self.resize_spin.setRange(100, 10000)
        self.resize_spin.setValue(1920)
        self.resize_spin.setSuffix(" px")
        self.resize_spin.setEnabled(False)
        opt_grid.addWidget(self.resize_spin, 4, 2, 1, 2)

        # ── Filename Prefix / Suffix ──
        prefix_label = QLabel(self.tr("Prefix"))
        prefix_label.setObjectName("fieldLabel")
        opt_grid.addWidget(prefix_label, 5, 0)
        self.prefix_edit = QLineEdit()
        self.prefix_edit.setPlaceholderText(self.tr("e.g. converted_"))
        self.prefix_edit.setMinimumWidth(100)
        self.prefix_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        opt_grid.addWidget(self.prefix_edit, 5, 1)

        suffix_label = QLabel(self.tr("Suffix"))
        suffix_label.setObjectName("fieldLabel")
        opt_grid.addWidget(suffix_label, 5, 2)
        self.suffix_edit = QLineEdit()
        self.suffix_edit.setPlaceholderText(self.tr("e.g. _web"))
        self.suffix_edit.setMinimumWidth(100)
        self.suffix_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        opt_grid.addWidget(self.suffix_edit, 5, 3)

        # ── Chroma Subsampling + sRGB ──
        self.chroma_chk = QCheckBox(self.tr("4:2:0 chroma (smaller JPEG files)"))
        self.chroma_chk.setChecked(False)
        self.chroma_chk.setToolTip(self.tr("Use 4:2:0 chroma subsampling instead of 4:4:4 for smaller JPEGs (slight color detail loss)"))
        opt_grid.addWidget(self.chroma_chk, 6, 0, 1, 2)

        self.srgb_chk = QCheckBox(self.tr("Convert colors to sRGB"))
        self.srgb_chk.setChecked(False)
        self.srgb_chk.setToolTip(self.tr("Convert embedded ICC profiles (e.g. Display P3) to sRGB for maximum compatibility"))
        opt_grid.addWidget(self.srgb_chk, 6, 2, 1, 2)

        # ── TIFF Compression + PNG Compression Level ──
        self.tiff_comp_label = QLabel(self.tr("TIFF compression"))
        self.tiff_comp_label.setObjectName("fieldLabel")
        opt_grid.addWidget(self.tiff_comp_label, 7, 0)
        self.tiff_comp_combo = QComboBox()
        self.tiff_comp_combo.addItems([self.tr("None"), "LZW", "Deflate"])
        opt_grid.addWidget(self.tiff_comp_combo, 7, 1)

        self.png_level_label = QLabel(self.tr("PNG compression"))
        self.png_level_label.setObjectName("fieldLabel")
        opt_grid.addWidget(self.png_level_label, 7, 2)
        self.png_level_spin = QSpinBox()
        self.png_level_spin.setRange(1, 9)
        self.png_level_spin.setValue(6)
        self.png_level_spin.setToolTip(self.tr("PNG compression level (1=fastest, 9=smallest)"))
        opt_grid.addWidget(self.png_level_spin, 7, 3)

        self.jpegli_chk = QCheckBox(self.tr("Jpegli encoder"))
        self.jpegli_chk.setChecked(False)
        if _jpegli_encoder():
            self.jpegli_chk.setToolTip(self.tr(
                "Write JPEGs with Jpegli: about 11 to 15% smaller at the same look with 4:2:0 chroma, "
                "a few percent at 4:4:4"))
        else:
            self.jpegli_chk.setEnabled(False)
            self.jpegli_chk.setToolTip(self.tr("Needs imagecodecs: pip install imagecodecs"))
        opt_grid.addWidget(self.jpegli_chk, 8, 0, 1, 2)

        scroll_layout.addWidget(opt_group)

        # ── Advanced output controls ──
        self.adv_toggle = QToolButton()
        self.adv_toggle.setObjectName("advancedToggle")
        self.adv_toggle.setCheckable(True)
        self.adv_toggle.setChecked(False)
        self.adv_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.adv_toggle.setText(self.tr("Advanced encoding    Naming, watermark, size target, limits"))
        self.adv_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.adv_toggle.toggled.connect(self._toggle_advanced)
        scroll_layout.addWidget(self.adv_toggle)

        self.adv_group = QGroupBox(self.tr("Advanced output controls"))
        self.adv_group.setVisible(False)
        adv_group = self.adv_group
        adv_grid = QGridLayout(adv_group)
        adv_grid.setHorizontalSpacing(10)
        adv_grid.setVerticalSpacing(10)
        adv_grid.setColumnStretch(0, 0)
        adv_grid.setColumnStretch(1, 1)
        adv_grid.setColumnStretch(2, 0)
        adv_grid.setColumnStretch(3, 1)

        template_label = QLabel(self.tr("Name template"))
        template_label.setObjectName("fieldLabel")
        adv_grid.addWidget(template_label, 0, 0)
        self.template_edit = QLineEdit()
        self.template_edit.setPlaceholderText(self.tr("{stem}  (overrides prefix/suffix)"))
        self.template_edit.setMinimumWidth(100)
        self.template_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.template_edit.setToolTip(
            self.tr("Output filename template. Tokens: {stem} {ext} {fmt} {src_dir} "
            "{rel_dir} {width} {height} {date[:FMT]} {seq[:###]}")
        )
        adv_grid.addWidget(self.template_edit, 0, 1)

        dpi_label = QLabel(self.tr("DPI"))
        dpi_label.setObjectName("fieldLabel")
        adv_grid.addWidget(dpi_label, 0, 2)
        self.dpi_spin = QSpinBox()
        self.dpi_spin.setRange(0, 2400)
        self.dpi_spin.setValue(0)
        self.dpi_spin.setSpecialValueText(self.tr("(unchanged)"))
        self.dpi_spin.setToolTip(self.tr("Set output DPI tag for JPEG/PNG/TIFF (0 = keep original)"))
        adv_grid.addWidget(self.dpi_spin, 0, 3)

        self.avif_speed_label = QLabel(self.tr("AVIF speed"))
        self.avif_speed_label.setObjectName("fieldLabel")
        adv_grid.addWidget(self.avif_speed_label, 1, 0)
        self.avif_speed_spin = QSpinBox()
        self.avif_speed_spin.setRange(0, 10)
        self.avif_speed_spin.setValue(6)
        self.avif_speed_spin.setToolTip(
            self.tr("AVIF encoding speed 0-10. Lower = smaller file, slower encode. "
            "0 = best compression, 10 = fastest.")
        )
        adv_grid.addWidget(self.avif_speed_spin, 1, 1)

        self.avif_codec_label = QLabel(self.tr("AVIF codec"))
        self.avif_codec_label.setObjectName("fieldLabel")
        adv_grid.addWidget(self.avif_codec_label, 1, 2)
        self.avif_codec_combo = QComboBox()
        self.avif_codec_combo.addItems(["Auto", "aom", "rav1e", "svt"])
        for index, name in enumerate(AVIF_CODEC_CHOICES):
            if name != "auto" and name not in _avif_encoders():
                item = self.avif_codec_combo.model().item(index)
                item.setEnabled(False)
                item.setToolTip(self.tr("This Pillow build doesn't include this encoder."))
        self.avif_codec_combo.setToolTip(
            self.tr("AVIF encoder. Auto lets Pillow choose. Encoders this Pillow build lacks are greyed out.")
        )
        adv_grid.addWidget(self.avif_codec_combo, 1, 3)

        self.frames_label = QLabel(self.tr("Multi-frame"))
        self.frames_label.setObjectName("fieldLabel")
        adv_grid.addWidget(self.frames_label, 2, 0)
        self.frames_combo = QComboBox()
        self.frames_combo.addItems([self.tr("First frame only"), self.tr("Extract all frames"), self.tr("Preserve animation")])
        self.frames_combo.setToolTip(
            self.tr("How to handle multi-frame sources (animated WebP/GIF/APNG, multi-page TIFF, HEIC sequences)")
        )
        adv_grid.addWidget(self.frames_combo, 2, 1)

        self.tone_map_label = QLabel(self.tr("Tone map"))
        self.tone_map_label.setObjectName("fieldLabel")
        adv_grid.addWidget(self.tone_map_label, 2, 2)
        self.tone_map_combo = QComboBox()
        self.tone_map_combo.addItems([self.tr("None"), "Reinhard", "Hable", "Clip"])
        self.tone_map_combo.setToolTip(
            self.tr("Turns HDR (PQ or HLG) pictures into normal ones. Other pictures aren't touched.")
        )
        adv_grid.addWidget(self.tone_map_combo, 2, 3)

        icc_label = QLabel(self.tr("ICC override"))
        icc_label.setObjectName("fieldLabel")
        adv_grid.addWidget(icc_label, 3, 0)
        self.icc_edit = QLineEdit()
        self.icc_edit.setPlaceholderText(self.tr("sRGB or path to .icc file"))
        self.icc_edit.setMinimumWidth(100)
        self.icc_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.icc_edit.setToolTip(
            self.tr("Embed a specific ICC profile. Enter 'sRGB' for built-in or "
            "a path to an .icc/.icm file. Leave empty to keep source profile.")
        )
        adv_grid.addWidget(self.icc_edit, 3, 1, 1, 3)

        watermark_label = QLabel(self.tr("Watermark"))
        watermark_label.setObjectName("fieldLabel")
        adv_grid.addWidget(watermark_label, 4, 0)
        self.watermark_edit = QLineEdit()
        self.watermark_edit.setPlaceholderText(self.tr("text|position|opacity  or  logo.png|position|opacity"))
        self.watermark_edit.setMinimumWidth(100)
        self.watermark_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.watermark_edit.setToolTip(
            self.tr("Watermark spec: 'TEXT|position|opacity' or 'image.png|position|opacity'. "
            "Positions: top-left, top, top-right, left, center, right, "
            "bottom-left, bottom, bottom-right. Opacity: 0.0-1.0.")
        )
        adv_grid.addWidget(self.watermark_edit, 4, 1, 1, 3)

        canvas_label = QLabel(self.tr("Canvas"))
        canvas_label.setObjectName("fieldLabel")
        adv_grid.addWidget(canvas_label, 5, 0)
        self.canvas_edit = QLineEdit()
        self.canvas_edit.setPlaceholderText(self.tr("WxH  (e.g. 1920x1080)"))
        self.canvas_edit.setMinimumWidth(100)
        self.canvas_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.canvas_edit.setToolTip(self.tr("Pad output to canvas size preserving aspect ratio"))
        adv_grid.addWidget(self.canvas_edit, 5, 1)

        canvas_bg_label = QLabel(self.tr("Canvas BG"))
        canvas_bg_label.setObjectName("fieldLabel")
        adv_grid.addWidget(canvas_bg_label, 5, 2)
        self.canvas_bg_edit = QLineEdit()
        self.canvas_bg_edit.setText("transparent")
        self.canvas_bg_edit.setMinimumWidth(100)
        self.canvas_bg_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.canvas_bg_edit.setToolTip(self.tr("Canvas background: 'transparent', '#RRGGBB', or named color"))
        self.canvas_bg_edit.textChanged.connect(lambda _text: self._clear_line_error(self.canvas_bg_edit))
        adv_grid.addWidget(self.canvas_bg_edit, 5, 3)

        self.xmp_sidecar_chk = QCheckBox(self.tr("Emit XMP sidecar"))
        self.xmp_sidecar_chk.setToolTip(self.tr("Write .xmp sidecar alongside output (Adobe Bridge / darktable convention)"))
        adv_grid.addWidget(self.xmp_sidecar_chk, 6, 0, 1, 2)

        self.recompress_chk = QCheckBox(self.tr("Recompress JPEG (lossless)"))
        self.recompress_chk.setToolTip(
            self.tr("For JPEG→JPEG: use jpegoptim/jpegtran for pixel-lossless size reduction "
            "instead of decode-re-encode. Requires jpegoptim or jpegtran on PATH.")
        )
        adv_grid.addWidget(self.recompress_chk, 6, 2, 1, 2)

        self.only_if_smaller_chk = QCheckBox(self.tr("Only if smaller by"))
        self.only_if_smaller_chk.setToolTip(self.tr("Discard output when it's not meaningfully smaller than input"))
        adv_grid.addWidget(self.only_if_smaller_chk, 7, 0)
        self.only_if_smaller_spin = QSpinBox()
        self.only_if_smaller_spin.setRange(1, 99)
        self.only_if_smaller_spin.setValue(20)
        self.only_if_smaller_spin.setSuffix(" %")
        self.only_if_smaller_spin.setEnabled(False)
        self.only_if_smaller_chk.toggled.connect(self.only_if_smaller_spin.setEnabled)
        adv_grid.addWidget(self.only_if_smaller_spin, 7, 1)

        target_label = QLabel(self.tr("Target KB"))
        target_label.setObjectName("fieldLabel")
        adv_grid.addWidget(target_label, 7, 2)
        self.target_kb_spin = QSpinBox()
        self.target_kb_spin.setRange(0, 100000)
        self.target_kb_spin.setValue(0)
        self.target_kb_spin.setSpecialValueText(self.tr("(disabled)"))
        self.target_kb_spin.setToolTip(self.tr("Binary-search quality to hit a target output size in KB (0 = disabled)"))
        adv_grid.addWidget(self.target_kb_spin, 7, 3)

        self.png_lossy_chk = QCheckBox(self.tr("Lossy PNG (pngquant)"))
        self.png_lossy_chk.setToolTip(
            self.tr("Run pngquant for 50-80% PNG size reduction via lossy quantization. "
            "Requires pngquant on PATH.")
        )
        adv_grid.addWidget(self.png_lossy_chk, 8, 0, 1, 2)

        self.background_label = QLabel(self.tr("JPEG background"))
        self.background_label.setObjectName("fieldLabel")
        adv_grid.addWidget(self.background_label, 8, 2)
        self.background_edit = QLineEdit("white")
        self.background_edit.setPlaceholderText("white")
        self.background_edit.setMinimumWidth(70)
        self.background_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.background_edit.setToolTip(self.tr(
            "JPEG can't store transparency, so see-through areas get this color. "
            "Use a name like white or black, or #RRGGBB."
        ))
        self.background_btn = QPushButton(self.tr("Pick"))
        self.background_btn.setToolTip(self.tr("Choose a color"))
        self.background_btn.clicked.connect(self._pick_background)
        self.background_edit.textChanged.connect(self._show_background_color)
        self._show_background_color()
        background_row = QHBoxLayout()
        background_row.setContentsMargins(0, 0, 0, 0)
        background_row.setSpacing(6)
        background_row.addWidget(self.background_edit, 1)
        background_row.addWidget(self.background_btn)
        adv_grid.addLayout(background_row, 8, 3)

        exclude_label = QLabel(self.tr("Exclude"))
        exclude_label.setObjectName("fieldLabel")
        adv_grid.addWidget(exclude_label, 9, 0)
        self.exclude_edit = QLineEdit()
        self.exclude_edit.setPlaceholderText("*.thumb.*; cache/**")
        self.exclude_edit.setMinimumWidth(100)
        self.exclude_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.exclude_edit.setToolTip(self.tr("Semicolon-separated glob patterns to skip during scan"))
        adv_grid.addWidget(self.exclude_edit, 9, 1)

        max_file_size_label = QLabel(self.tr("Max file"))
        max_file_size_label.setObjectName("fieldLabel")
        adv_grid.addWidget(max_file_size_label, 9, 2)
        self.max_file_size_edit = QLineEdit()
        self.max_file_size_edit.setPlaceholderText("500MB")
        self.max_file_size_edit.setMinimumWidth(100)
        self.max_file_size_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.max_file_size_edit.setToolTip(self.tr("Skip files larger than this size (B, KB, MB, GB, TB)"))
        self.max_file_size_edit.textChanged.connect(lambda _text: self._clear_line_error(self.max_file_size_edit))
        adv_grid.addWidget(self.max_file_size_edit, 9, 3)

        max_pixels_label = QLabel(self.tr("Max pixels"))
        max_pixels_label.setObjectName("fieldLabel")
        adv_grid.addWidget(max_pixels_label, 10, 0)
        self.max_pixels_spin = QSpinBox()
        self.max_pixels_spin.setRange(1, 2_147_483_647)
        self.max_pixels_spin.setValue(DEFAULT_MAX_PIXELS)
        self.max_pixels_spin.setSuffix(self.tr(" px"))
        self.max_pixels_spin.setToolTip(
            self.tr("Reject decoded images above this pixel count (default: 64 million)")
        )
        adv_grid.addWidget(self.max_pixels_spin, 10, 1)

        max_frames_label = QLabel(self.tr("Max frames"))
        max_frames_label.setObjectName("fieldLabel")
        adv_grid.addWidget(max_frames_label, 10, 2)
        self.max_frames_spin = QSpinBox()
        self.max_frames_spin.setRange(1, 100_000)
        self.max_frames_spin.setValue(DEFAULT_MAX_FRAMES)
        self.max_frames_spin.setToolTip(
            self.tr("Reject animated or multi-page inputs above this frame count")
        )
        adv_grid.addWidget(self.max_frames_spin, 10, 3)

        max_decoded_bytes_label = QLabel(self.tr("Max decoded bytes"))
        max_decoded_bytes_label.setObjectName("fieldLabel")
        adv_grid.addWidget(max_decoded_bytes_label, 11, 0)
        self.max_decoded_bytes_edit = QLineEdit("512MB")
        self.max_decoded_bytes_edit.setPlaceholderText("512MB")
        self.max_decoded_bytes_edit.setMinimumWidth(100)
        self.max_decoded_bytes_edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.max_decoded_bytes_edit.setToolTip(
            self.tr("Reject decoded pixels above this estimate (B, KB, MB, GB, or TB)")
        )
        self.max_decoded_bytes_edit.textChanged.connect(
            lambda _text: self._clear_line_error(self.max_decoded_bytes_edit)
        )
        adv_grid.addWidget(self.max_decoded_bytes_edit, 11, 1)

        max_decode_seconds_label = QLabel(self.tr("Max decode time"))
        max_decode_seconds_label.setObjectName("fieldLabel")
        adv_grid.addWidget(max_decode_seconds_label, 11, 2)
        self.max_decode_seconds_spin = QDoubleSpinBox()
        self.max_decode_seconds_spin.setRange(0.0, 86_400.0)
        self.max_decode_seconds_spin.setDecimals(1)
        self.max_decode_seconds_spin.setSingleStep(0.5)
        self.max_decode_seconds_spin.setValue(DEFAULT_MAX_DECODE_SECONDS)
        self.max_decode_seconds_spin.setSuffix(self.tr(" s"))
        self.max_decode_seconds_spin.setSpecialValueText(self.tr("(disabled)"))
        self.max_decode_seconds_spin.setToolTip(
            self.tr("Reject a source when decoding exceeds this time; 0 disables the limit")
        )
        adv_grid.addWidget(self.max_decode_seconds_spin, 11, 3)

        # ── Batch editing layer ──
        self.edit_group = QGroupBox(self.tr("Batch edits"))
        self.edit_group.setToolTip(
            self.tr("Apply the same adjustments, effects, border, or social canvas to every output")
        )
        edit_grid = QGridLayout(self.edit_group)
        edit_grid.setHorizontalSpacing(10)
        edit_grid.setVerticalSpacing(8)
        edit_grid.setColumnStretch(1, 1)
        edit_grid.setColumnStretch(3, 1)

        edit_preset_label = QLabel(self.tr("Look preset"))
        edit_preset_label.setObjectName("fieldLabel")
        edit_grid.addWidget(edit_preset_label, 0, 0)
        self.edit_preset_combo = QComboBox()
        self.edit_preset_combo.addItem(self.tr("(none)"), "")
        for name in sorted(ADJUST_PRESETS):
            self.edit_preset_combo.addItem(name.title(), name)
        self.edit_preset_combo.setToolTip(
            self.tr("Apply a named look; numeric controls below stack on top of it")
        )
        edit_grid.addWidget(self.edit_preset_combo, 0, 1)

        social_label = QLabel(self.tr("Social canvas"))
        social_label.setObjectName("fieldLabel")
        edit_grid.addWidget(social_label, 0, 2)
        self.social_combo = QComboBox()
        self.social_combo.addItem(self.tr("(none)"), "")
        for name in sorted(SOCIAL_PRESETS):
            self.social_combo.addItem(name, name)
        self.social_combo.setToolTip(
            self.tr("Pad output to a platform canvas when Canvas is blank")
        )
        edit_grid.addWidget(self.social_combo, 0, 3)

        def _add_edit_spin(attr, label_text, row, column, minimum, maximum, value=0, suffix=""):
            label = QLabel(self.tr(label_text))
            label.setObjectName("fieldLabel")
            edit_grid.addWidget(label, row, column)
            spin = QSpinBox()
            spin.setRange(minimum, maximum)
            spin.setValue(value)
            if suffix:
                spin.setSuffix(suffix)
            spin.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            setattr(self, attr, spin)
            edit_grid.addWidget(spin, row, column + 1)

        _add_edit_spin("brightness_spin", "Brightness", 1, 0, -100, 100)
        _add_edit_spin("contrast_spin", "Contrast", 1, 2, -100, 100)
        _add_edit_spin("saturation_spin", "Saturation", 2, 0, -100, 100)
        _add_edit_spin("sharpness_spin", "Sharpness", 2, 2, 0, 100)

        blur_label = QLabel(self.tr("Blur"))
        blur_label.setObjectName("fieldLabel")
        edit_grid.addWidget(blur_label, 3, 0)
        self.blur_spin = QDoubleSpinBox()
        self.blur_spin.setRange(0.0, 20.0)
        self.blur_spin.setDecimals(1)
        self.blur_spin.setSingleStep(0.5)
        self.blur_spin.setSuffix(" px")
        self.blur_spin.setToolTip(self.tr("Gaussian blur radius, 0-20 pixels"))
        edit_grid.addWidget(self.blur_spin, 3, 1)

        _add_edit_spin("hue_spin", "Hue", 3, 2, 0, 360, suffix="°")
        _add_edit_spin("vignette_spin", "Vignette", 4, 0, 0, 100, suffix=" %")
        _add_edit_spin("grain_spin", "Film grain", 4, 2, 0, 100, suffix=" %")

        self.grayscale_chk = QCheckBox(self.tr("Grayscale"))
        self.grayscale_chk.setToolTip(self.tr("Convert output colors to grayscale"))
        edit_grid.addWidget(self.grayscale_chk, 5, 0)
        self.sepia_chk = QCheckBox(self.tr("Sepia"))
        self.sepia_chk.setToolTip(self.tr("Apply a warm sepia tone"))
        edit_grid.addWidget(self.sepia_chk, 5, 1)
        self.invert_chk = QCheckBox(self.tr("Invert"))
        self.invert_chk.setToolTip(self.tr("Invert output colors"))
        edit_grid.addWidget(self.invert_chk, 5, 2)

        tint_label = QLabel(self.tr("Tint"))
        tint_label.setObjectName("fieldLabel")
        edit_grid.addWidget(tint_label, 6, 0)
        self.tint_edit = QLineEdit()
        self.tint_edit.setPlaceholderText(self.tr("#3a6ea5@25"))
        self.tint_edit.setToolTip(self.tr("Color tint as COLOR@STRENGTH, for example #3a6ea5@25"))
        edit_grid.addWidget(self.tint_edit, 6, 1)

        border_label = QLabel(self.tr("Border"))
        border_label.setObjectName("fieldLabel")
        edit_grid.addWidget(border_label, 6, 2)
        self.border_width_spin = QSpinBox()
        self.border_width_spin.setRange(0, 100)
        self.border_width_spin.setSuffix(" px")
        self.border_width_spin.setToolTip(self.tr("Solid border width; 0 disables the border"))
        edit_grid.addWidget(self.border_width_spin, 6, 3)

        border_color_label = QLabel(self.tr("Border color"))
        border_color_label.setObjectName("fieldLabel")
        edit_grid.addWidget(border_color_label, 7, 0)
        self.border_color_edit = QLineEdit("#ffffff")
        self.border_color_edit.setPlaceholderText(self.tr("#ffffff"))
        self.border_color_edit.setToolTip(self.tr("Border color as #RRGGBB or a named color"))
        edit_grid.addWidget(self.border_color_edit, 7, 1, 1, 3)

        self.keep_dates_chk = QCheckBox(self.tr("Keep the original's file dates"))
        self.keep_dates_chk.setChecked(True)
        self.keep_dates_chk.setToolTip(self.tr(
            "Converted files get the original's modified date (and on Windows, its created "
            "date), so albums still sort by when the photos were taken"
        ))
        psnr_label = QLabel(self.tr("Target PSNR"))
        psnr_label.setObjectName("fieldLabel")
        adv_grid.addWidget(psnr_label, 12, 0)
        self.target_psnr_spin = QDoubleSpinBox()
        self.target_psnr_spin.setRange(0, 99)
        self.target_psnr_spin.setDecimals(1)
        self.target_psnr_spin.setSingleStep(0.5)
        self.target_psnr_spin.setSuffix(" dB")
        self.target_psnr_spin.setSpecialValueText(self.tr("(disabled)"))
        self.target_psnr_spin.setToolTip(self.tr(
            "Use the lowest quality whose PSNR still reaches this many dB (0 = disabled)"
        ))
        adv_grid.addWidget(self.target_psnr_spin, 12, 1)

        ssim2_label = QLabel(self.tr("Target SSIMULACRA2"))
        ssim2_label.setObjectName("fieldLabel")
        adv_grid.addWidget(ssim2_label, 12, 2)
        self.target_ssim2_spin = QDoubleSpinBox()
        self.target_ssim2_spin.setRange(0, 100)
        self.target_ssim2_spin.setDecimals(1)
        self.target_ssim2_spin.setSpecialValueText(self.tr("(disabled)"))
        self._ssim2_ready = importlib.util.find_spec("ssimulacra2") is not None
        self.target_ssim2_spin.setEnabled(self._ssim2_ready)
        self.target_ssim2_spin.setToolTip(
            self.tr("Use the lowest quality whose SSIMULACRA2 score still reaches this (0 = disabled)")
            if self._ssim2_ready
            else self.tr("Needs the ssimulacra2 package (pip install ssimulacra2)")
        )
        adv_grid.addWidget(self.target_ssim2_spin, 12, 3)
        self._quality_target_spins = (self.target_kb_spin, self.target_psnr_spin, self.target_ssim2_spin)
        for spin in self._quality_target_spins:
            spin.valueChanged.connect(lambda value, spin=spin: self._keep_one_quality_target(spin, value))

        self.verify_quality_chk = QCheckBox(self.tr("Check quality after saving"))
        self._verify_ready = bool(BUTTERAUGLI_PATH or HAS_FQM)
        self.verify_quality_chk.setEnabled(self._verify_ready)
        self.verify_quality_chk.setToolTip(
            self.tr("Compare each output with its original and add the score to the activity log and reports")
            if self._verify_ready
            else self.tr("Needs butteraugli or ffmpeg-quality-metrics on PATH")
        )
        adv_grid.addWidget(self.verify_quality_chk, 13, 0, 1, 4)

        adv_grid.addWidget(self.keep_dates_chk, 14, 0, 1, 4)
        adv_grid.addWidget(self.edit_group, 15, 0, 1, 4)

        scroll_layout.addWidget(adv_group)

        # Input-family filtering is an advanced scan concern, so keep it after
        # the primary output recipe instead of interrupting the core 1 -> 2 flow.
        scroll_layout.removeWidget(self.filter_toggle)
        scroll_layout.removeWidget(filter_group)
        scroll_layout.addWidget(self.filter_toggle)
        scroll_layout.addWidget(filter_group)

        # Show/hide format-specific controls after every dependent widget exists.
        self.fmt_combo.currentIndexChanged.connect(self._on_format_changed)
        self._on_format_changed(self.fmt_combo.currentIndex())

        # ── Actions ──
        action_bar = QFrame()
        action_bar.setParent(convert_page)
        action_bar.setObjectName("actionBar")
        actions = QVBoxLayout(action_bar)
        actions.setContentsMargins(12, 10, 12, 10)
        actions.setSpacing(8)
        primary_actions = QHBoxLayout()
        primary_actions.setContentsMargins(0, 0, 0, 0)
        primary_actions.setSpacing(10)
        secondary_actions = QHBoxLayout()
        secondary_actions.setContentsMargins(0, 0, 0, 0)
        secondary_actions.setSpacing(10)
        output_actions = QHBoxLayout()
        output_actions.setContentsMargins(0, 0, 0, 0)
        output_actions.setSpacing(10)

        self.scan_btn = QPushButton(self.tr("Scan source"))
        self.scan_btn.setObjectName("primaryBtn")
        self.scan_btn.setIcon(_create_line_icon("scan", CAT["crust"]))
        self.scan_btn.clicked.connect(self._scan)
        primary_actions.addWidget(self.scan_btn)

        self.convert_btn = QPushButton(self.tr("Convert batch"))
        self.convert_btn.setObjectName("primaryBtn")
        self.convert_btn.setEnabled(False)
        self.convert_btn.setToolTip(self.tr("Scan a source folder to enable conversion"))
        self.convert_btn.setIcon(_create_line_icon("play", CAT["crust"]))
        self.convert_btn.clicked.connect(self._convert)
        primary_actions.addWidget(self.convert_btn)

        self.stop_btn = QPushButton(self.tr("Cancel"))
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip(self.tr("Available while a conversion is running"))
        self.stop_btn.setIcon(_create_line_icon("cancel", CAT["crust"]))
        self.stop_btn.clicked.connect(self._stop)
        primary_actions.addWidget(self.stop_btn)

        self.pause_btn = QPushButton(self.tr("Pause"))
        self.pause_btn.setObjectName("secondaryBtn")
        self.pause_btn.setEnabled(False)
        self.pause_btn.setToolTip(self.tr("Available while a conversion is running"))
        self.pause_btn.setAccessibleName(self.tr("Pause/Resume conversion"))
        self.pause_btn.setIcon(_create_line_icon("pause"))
        self.pause_btn.clicked.connect(self._toggle_pause)
        primary_actions.addWidget(self.pause_btn)

        self.paste_btn = QPushButton(self.tr("Paste image"))
        self.paste_btn.setObjectName("secondaryBtn")
        self.paste_btn.setToolTip(self.tr("Paste an image from the clipboard as a temporary PNG input"))
        self.paste_btn.setIcon(_create_line_icon("paste"))
        self.paste_btn.clicked.connect(self._paste_clipboard)

        primary_actions.addStretch()

        secondary_actions.addWidget(self.paste_btn)

        self.manage_plugins_btn = QPushButton(self.tr("Plugins"))
        self.manage_plugins_btn.setObjectName("secondaryBtn")
        self.manage_plugins_btn.setToolTip(self.tr("Review plugin trust status"))
        self.manage_plugins_btn.setIcon(_create_line_icon("plugins"))
        self.manage_plugins_btn.clicked.connect(self._open_plugin_trust)
        secondary_actions.addWidget(self.manage_plugins_btn)

        self.watch_folders_btn = QPushButton(self.tr("Watch"))
        self.watch_folders_btn.setObjectName("secondaryBtn")
        self.watch_folders_btn.setToolTip(self.tr("Manage hot-folder watch profiles"))
        self.watch_folders_btn.setAccessibleName(self.tr("Watch folder profiles"))
        self.watch_folders_btn.setIcon(_create_line_icon("watch"))
        self.watch_folders_btn.clicked.connect(self._open_watch_folders)
        secondary_actions.addWidget(self.watch_folders_btn)

        self.history_btn = QPushButton(self.tr("History"))
        self.history_btn.setObjectName("secondaryBtn")
        self.history_btn.setToolTip(self.tr("Review redacted local batch history"))
        self.history_btn.setAccessibleName(self.tr("Batch history"))
        self.history_btn.setIcon(_create_line_icon("history"))
        self.history_btn.clicked.connect(self._open_batch_history)
        secondary_actions.addWidget(self.history_btn)

        self.shell_btn = QPushButton(self.tr("File manager"))
        self.shell_btn.setObjectName("secondaryBtn")
        self.shell_btn.setToolTip(self.tr("Manage file-manager context-menu integration"))
        self.shell_btn.setAccessibleName(self.tr("Shell integration"))
        self.shell_btn.setIcon(_create_line_icon("file-manager"))
        self.shell_btn.clicked.connect(self._open_shell_integration)
        secondary_actions.addWidget(self.shell_btn)

        self.dedup_btn = QPushButton(self.tr("Find similar"))
        self.dedup_btn.setObjectName("secondaryBtn")
        self.dedup_btn.setAccessibleName(self.tr("Duplicate review"))
        self.dedup_btn.setIcon(_create_line_icon("similar"))
        self.dedup_btn.setEnabled(False)
        self.dedup_btn.setToolTip(self.tr("Scan a source folder to review similar images"))
        self.dedup_btn.clicked.connect(self._check_duplicates)
        secondary_actions.addWidget(self.dedup_btn)

        self.auto_open_chk = QCheckBox(self.tr("Auto-open output"))
        self.auto_open_chk.setChecked(False)
        self.auto_open_chk.setToolTip(self.tr("Automatically open the output folder when conversion finishes"))
        secondary_actions.addStretch()
        output_actions.addStretch()
        output_actions.addWidget(self.auto_open_chk)

        when_done_label = QLabel(self.tr("After conversion:"))
        when_done_label.setObjectName("fieldLabel")
        output_actions.addWidget(when_done_label)
        self.when_done_combo = QComboBox()
        self.when_done_combo.addItems([self.tr("Do nothing"), self.tr("Close app"), self.tr("Sleep"), self.tr("Shutdown")])
        self.when_done_combo.setToolTip(self.tr("Action to take after batch conversion completes"))
        self.when_done_combo.setAccessibleName(self.tr("When done action"))
        self.when_done_combo.setFixedWidth(130)
        output_actions.addWidget(self.when_done_combo)

        self.open_output_btn = QPushButton(self.tr("Open output"))
        self.open_output_btn.setObjectName("secondaryBtn")
        self.open_output_btn.setEnabled(False)
        self.open_output_btn.setToolTip(self.tr("Available after at least one image is converted"))
        self.open_output_btn.setIcon(_create_line_icon("folder"))
        self.open_output_btn.clicked.connect(self._open_output)
        output_actions.addWidget(self.open_output_btn)

        actions.addLayout(primary_actions)
        actions.addLayout(secondary_actions)
        actions.addLayout(output_actions)

        # Keep the legacy management controls alive for command/API parity.
        # The redesigned shell exposes these destinations through the rail.
        self._utility_sink = action_bar
        self._utility_sink.setVisible(False)
        for button in (self.history_btn, self.watch_folders_btn, self.manage_plugins_btn):
            button.setObjectName("topNavBtn")

        self.more_btn = QToolButton()
        self.more_btn.setObjectName("topNavBtn")
        self.more_btn.setText(self.tr("More"))
        self.more_btn.setIcon(_create_line_icon("more"))
        self.more_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_btn.setAccessibleName(self.tr("More tools"))
        self.more_btn.setToolTip(self.tr("Open additional tools and exports"))
        more_menu = QMenu(self.more_btn)
        more_menu.addAction(_create_line_icon("paste"), self.tr("Paste image"), self._paste_clipboard)
        more_menu.addAction(_create_line_icon("file-manager"), self.tr("File manager integration"), self._open_shell_integration)
        self._dedup_action = more_menu.addAction(_create_line_icon("similar"), self.tr("Find similar images"), self._check_duplicates)
        self._dedup_action.setEnabled(False)
        more_menu.addSeparator()
        more_menu.addAction(self.tr("Command palette"), self._open_command_palette)
        more_menu.addSeparator()
        self._locale_menu = more_menu.addMenu(self.tr("Language"))
        self._locale_actions = {}
        locale_preference = _gui_locale_preference()
        for code, label in _offered_gui_locales():
            action = self._locale_menu.addAction(self._gui_locale_label(code))
            action.setCheckable(True)
            action.setChecked(code == locale_preference)
            action.setStatusTip(self.tr("Choose the GUI language; restart to apply a change."))
            action.triggered.connect(
                lambda _checked=False, selected=code: self._select_gui_locale(selected)
            )
            self._locale_actions[code] = action
        self.more_btn.setMenu(more_menu)
        secondary_actions.addWidget(self.more_btn)

        # ── Stats bar ──
        stats_frame = QFrame()
        stats_frame.setObjectName("statsFrame")
        self.stats_frame = stats_frame
        stats_layout = QGridLayout(stats_frame)
        stats_layout.setContentsMargins(10, 10, 10, 10)
        stats_layout.setSpacing(8)

        self.stat_files = self._make_stat("0", self.tr("Files Found"))
        self.stat_size = self._make_stat("0 B", self.tr("Total Size"))
        self.stat_done = self._make_stat("0", self.tr("Converted"))
        self.stat_skipped = self._make_stat("0", self.tr("Skipped"))
        self.stat_failed = self._make_stat("0", self.tr("Failed"))
        self.stat_saved = self._make_stat("0 B", self.tr("Space Saved"))

        for index, w in enumerate([
            self.stat_files, self.stat_size, self.stat_done,
            self.stat_skipped, self.stat_failed, self.stat_saved,
        ]):
            stats_layout.addWidget(w, index // 2, index % 2)
        stats_frame.setVisible(False)

        # ── Scan review table ──
        self._review_toggle = QToolButton()
        self._review_toggle.setObjectName("advancedToggle")
        self._review_toggle.setCheckable(True)
        self._review_toggle.setChecked(False)
        self._review_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self._review_toggle.setText(self.tr("Show scan review table"))
        self._review_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._review_toggle.setToolTip(self.tr("Toggle file-level scan results table"))
        self._review_toggle.toggled.connect(self._toggle_review_table)
        self._review_toggle.setVisible(False)
        scroll_layout.addWidget(self._review_toggle)

        self._review_table = QTableWidget(0, 7)
        self._review_table.setHorizontalHeaderLabels([self.tr("Preview"), self.tr("File"), self.tr("Format"), self.tr("Size"), self.tr("Output"), self.tr("Est. Output"), self.tr("Warnings")])
        self._review_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self._review_table.setColumnWidth(0, 52)
        self._review_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in range(2, 7):
            self._review_table.horizontalHeader().setSectionResizeMode(
                c, QHeaderView.ResizeMode.ResizeToContents)
        self._review_table.setIconSize(QSize(48, 48))
        self._review_table.verticalHeader().setDefaultSectionSize(52)
        # Size columns from the rows on screen; measuring 10,000 rows stalls.
        self._review_table.horizontalHeader().setResizeContentsPrecision(0)
        self._thumb_items: dict[str, QTableWidgetItem] = {}
        self._review_fill = None
        self._review_fill_gen = 0
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(60)
        self._thumb_timer.timeout.connect(self._request_visible_thumbnails)
        self._review_table.verticalScrollBar().valueChanged.connect(lambda *_: self._thumb_timer.start())
        self._review_table.horizontalHeader().sortIndicatorChanged.connect(lambda *_: self._thumb_timer.start())
        self._review_viewport = self._review_table.viewport()
        self._review_viewport.installEventFilter(self)
        self._review_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._review_table.customContextMenuRequested.connect(self._review_table_menu)
        self._review_table.cellDoubleClicked.connect(lambda row, _column: self._compare_review_row(row))
        self._review_table.setToolTip(self.tr("Double-click a file, or right-click it, to compare it before and after"))
        self._review_table.setDragEnabled(True)
        self._review_table.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self._review_table.startDrag = self._review_table_start_drag
        self._thumb_loader: _ThumbnailLoader | None = None
        self._review_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._review_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._review_table.setSortingEnabled(True)
        self._review_table.setAlternatingRowColors(True)
        self._review_table.setAccessibleName(self.tr("Scan review table"))
        self._review_table.setAccessibleDescription(self.tr("File-level scan results with format, size, and warnings"))
        self._review_table.setVisible(False)
        self._review_table.setMaximumHeight(360)
        scroll_layout.addWidget(self._review_table)

        # ── Progress ──
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setValue(0)
        self.progress_bar.setProperty("tone", "ready")
        self.progress_bar.setVisible(False)

        summary_panel = QFrame()
        summary_panel.setObjectName("summaryPanel")
        summary_panel.setMinimumWidth(272)
        summary_panel.setMaximumWidth(360)
        self.summary_panel = summary_panel
        summary_layout = QVBoxLayout(summary_panel)
        summary_layout.setContentsMargins(16, 16, 16, 16)
        summary_layout.setSpacing(10)

        summary_title = QLabel(self.tr("Batch summary"))
        summary_title.setObjectName("sectionTitle")
        summary_layout.addWidget(summary_title)

        summary_empty = QFrame()
        summary_empty.setObjectName("summaryEmpty")
        self.summary_empty = summary_empty
        summary_empty_layout = QVBoxLayout(summary_empty)
        summary_empty_layout.setContentsMargins(14, 18, 14, 18)
        summary_empty_layout.setSpacing(6)
        summary_empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.summary_icon = QLabel()
        self.summary_icon.setObjectName("summaryIcon")
        self.summary_icon.setPixmap(_create_line_icon("folder", CAT["overlay1"], 42).pixmap(QSize(42, 42)))
        self.summary_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.summary_icon.setAccessibleName(self.tr("Batch readiness"))
        self.summary_headline = QLabel(self.tr("No files scanned yet"))
        self.summary_headline.setObjectName("summaryHeadline")
        self.summary_headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.summary_detail = QLabel(self.tr("Scan a folder to review files and estimated output."))
        self.summary_detail.setObjectName("summaryDetail")
        self.summary_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.summary_detail.setWordWrap(True)
        summary_empty_layout.addWidget(self.summary_icon)
        summary_empty_layout.addWidget(self.summary_headline)
        summary_empty_layout.addWidget(self.summary_detail)
        summary_layout.addWidget(summary_empty, 1)

        summary_layout.addWidget(stats_frame)
        summary_layout.addWidget(self.progress_bar)
        self.progress_label = QLabel(self.tr("Ready to scan"))
        self.progress_label.setObjectName("progressLabel")
        self.progress_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        summary_layout.addWidget(self.progress_label)

        self.scan_btn.setMinimumHeight(42)
        self.convert_btn.setMinimumHeight(42)
        summary_layout.addWidget(self.scan_btn)
        summary_layout.addWidget(self.convert_btn)

        self.run_controls_container = QWidget()
        run_controls = QHBoxLayout(self.run_controls_container)
        run_controls.setContentsMargins(0, 0, 0, 0)
        run_controls.setSpacing(8)
        run_controls.addWidget(self.pause_btn)
        run_controls.addWidget(self.stop_btn)
        self.run_controls_container.setVisible(False)
        summary_layout.addWidget(self.run_controls_container)

        summary_separator = QFrame()
        summary_separator.setObjectName("separator")
        self.summary_separator = summary_separator
        summary_layout.addWidget(summary_separator)

        self.auto_open_chk.setText(self.tr("Open output when finished"))
        summary_layout.addWidget(self.auto_open_chk)
        when_done_row = QGridLayout()
        when_done_row.setHorizontalSpacing(8)
        when_done_row.setColumnStretch(1, 1)
        when_done_label.setText(self.tr("When finished"))
        self.when_done_label = when_done_label
        when_done_row.addWidget(when_done_label, 0, 0)
        self.when_done_combo.setMinimumWidth(120)
        self.when_done_combo.setMaximumWidth(16777215)
        when_done_row.addWidget(self.when_done_combo, 0, 1)
        summary_layout.addLayout(when_done_row)
        summary_layout.addWidget(self.open_output_btn)

        # Match the redesigned two-step workspace: Source and Output recipe
        # share the first row, while power-user controls remain disclosed only
        # when requested.
        scroll_layout.removeWidget(io_group)
        scroll_layout.removeWidget(opt_group)
        self.recipe_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.recipe_splitter.setObjectName("recipeSplitter")
        self.recipe_splitter.addWidget(io_group)
        self.recipe_splitter.addWidget(opt_group)
        self.recipe_splitter.setStretchFactor(0, 1)
        self.recipe_splitter.setStretchFactor(1, 1)
        self.recipe_splitter.setSizes([620, 540])
        scroll_layout.insertWidget(0, self.recipe_splitter)

        adv_grid.removeWidget(self.edit_group)
        self.edit_group.setVisible(False)
        self.edit_toggle = QToolButton()
        self.edit_toggle.setObjectName("advancedToggle")
        self.edit_toggle.setCheckable(True)
        self.edit_toggle.setChecked(False)
        self.edit_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.edit_toggle.setText(self.tr("Batch edits    No adjustments"))
        self.edit_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.edit_toggle.setToolTip(self.tr("Show or hide batch image adjustments"))
        self.edit_toggle.toggled.connect(self._toggle_batch_edits)
        scroll_layout.addWidget(self.edit_toggle)
        scroll_layout.addWidget(self.edit_group)

        scroll_layout.addStretch(1)

        # ── Log + controls ──
        log_header = QHBoxLayout()
        log_label = QLabel(self.tr("Activity"))
        log_label.setObjectName("sectionTitle")
        log_header.addWidget(log_label)
        log_header.addStretch()

        self.export_log_btn = QPushButton(self.tr("Export log"))
        self.export_log_btn.setObjectName("miniBtn")
        self.export_log_btn.setToolTip(self.tr("Save the conversion log as a text file"))
        self.export_log_btn.setIcon(_create_line_icon("export"))
        self.export_log_btn.clicked.connect(self._export_log)
        log_header.addWidget(self.export_log_btn)

        self.export_csv_btn = QPushButton(self.tr("Export report"))
        self.export_csv_btn.setObjectName("miniBtn")
        self.export_csv_btn.setToolTip(self.tr("Export conversion results as a CSV or JSON report"))
        self.export_csv_btn.setIcon(_create_line_icon("export"))
        self.export_csv_btn.clicked.connect(self._export_csv)
        log_header.addWidget(self.export_csv_btn)

        self.export_support_btn = QPushButton(self.tr("Export diagnostics"))
        self.export_support_btn.setObjectName("miniBtn")
        self.export_support_btn.setToolTip(self.tr("Save redacted diagnostics for support"))
        self.export_support_btn.setIcon(_create_line_icon("export"))
        self.export_support_btn.clicked.connect(self._export_support_bundle)
        log_header.addWidget(self.export_support_btn)

        self.clear_log_btn = QPushButton(self.tr("Clear log"))
        self.clear_log_btn.setObjectName("miniBtn")
        self.clear_log_btn.setToolTip(self.tr("Clear the log output"))
        self.clear_log_btn.setIcon(_create_line_icon("clear"))
        self.clear_log_btn.clicked.connect(self._clear_log)
        log_header.addWidget(self.clear_log_btn)

        self.activity_toggle = QToolButton()
        self.activity_toggle.setObjectName("activityToggle")
        self.activity_toggle.setCheckable(True)
        self.activity_toggle.setChecked(True)
        self.activity_toggle.setArrowType(Qt.ArrowType.DownArrow)
        self.activity_toggle.setToolTip(self.tr("Show or hide activity details"))
        self.activity_toggle.setAccessibleName(self.tr("Toggle activity details"))
        self.activity_toggle.toggled.connect(self._toggle_activity)
        log_header.addWidget(self.activity_toggle)

        log_container = QFrame()
        log_container.setObjectName("activityPanel")
        log_container.setMaximumHeight(240)
        self.log_container = log_container
        log_container_layout = QVBoxLayout(log_container)
        log_container_layout.setContentsMargins(12, 8, 12, 10)
        log_container_layout.setSpacing(6)
        log_container_layout.addLayout(log_header)

        self.log_body = QWidget()
        log_body_layout = QVBoxLayout(self.log_body)
        log_body_layout.setContentsMargins(0, 0, 0, 0)
        log_body_layout.setSpacing(6)

        log_filter_bar = QHBoxLayout()
        log_filter_bar.setSpacing(4)
        self._log_filter_edit = QLineEdit()
        self._log_filter_edit.setPlaceholderText(self.tr("Filter activity by keyword..."))
        self._log_filter_edit.setToolTip(self.tr("Filter activity by keyword"))
        self._log_filter_edit.setAccessibleName(self.tr("Log filter"))
        self._log_filter_edit.setClearButtonEnabled(True)
        self._log_filter_debounce = QTimer(self)
        self._log_filter_debounce.setSingleShot(True)
        self._log_filter_debounce.setInterval(250)
        self._log_filter_debounce.timeout.connect(lambda: self._apply_log_filter(self._log_filter_edit.text()))
        self._log_filter_edit.textChanged.connect(lambda _: self._log_filter_debounce.start())
        log_filter_bar.addWidget(self._log_filter_edit, 1)
        log_body_layout.addLayout(log_filter_bar)
        self._log_lines: list[str] = []

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText(self.tr("Scan a source folder to see matching files, warnings, and conversion results."))
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.log_view.customContextMenuRequested.connect(self._on_log_context_menu)
        log_body_layout.addWidget(self.log_view, 1)
        log_container_layout.addWidget(self.log_body, 1)

        # ── Splitters: recipe above, Activity + Batch summary below ──
        workspace = QSplitter(Qt.Orientation.Horizontal)
        workspace.setObjectName("workspaceSplitter")
        self.workspace_splitter = workspace
        workspace.addWidget(log_container)
        workspace.addWidget(summary_panel)
        workspace.setStretchFactor(0, 1)
        workspace.setStretchFactor(1, 0)
        workspace.setSizes([820, 320])
        summary_panel.setMaximumHeight(240)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter = splitter
        splitter.addWidget(scroll)
        splitter.addWidget(workspace)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([590, 220])
        root.addWidget(splitter, 1)

        self.convert_action_dock = QFrame()
        self.convert_action_dock.setObjectName("convertDock")
        dock = QHBoxLayout(self.convert_action_dock)
        dock.setContentsMargins(10, 8, 10, 8)
        dock.setSpacing(10)
        self.paste_btn.setMinimumWidth(116)
        self.scan_btn.setMinimumWidth(150)
        self.convert_btn.setMinimumWidth(170)
        self.open_output_btn.setMinimumWidth(140)
        dock.addWidget(self.paste_btn)
        dock.addWidget(self.scan_btn)
        dock.addWidget(self.convert_btn)
        dock.addWidget(self.open_output_btn)
        dock.addStretch(1)
        dock.addWidget(self.when_done_label)
        dock.addWidget(self.when_done_combo)
        root.addWidget(self.convert_action_dock)

        self._build_management_pages()
        self._select_workspace_page("convert")

        # ── Status bar ──
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.setVisible(False)
        self._apply_tab_order()
        self._set_workflow_state(
            self.tr("Ready to scan"),
            self.tr("Scan a folder to review files and estimated output."),
        )
        self._sync_responsive_layout()

    def _apply_tab_order(self):
        """Keep keyboard focus aligned with the visible Source -> Recipe -> Run flow."""
        chain = [
            self.src_edit, self.src_btn, self.recent_btn,
            self.dst_edit, self.dst_btn,
            self.recursive_chk, self.structure_chk, self.inplace_chk,
            self.fmt_combo, self._preset_btn, self.quality_slider,
            self.workers_spin, self.meta_combo, self.skip_existing_chk,
            self.resize_chk, self.filter_toggle, self.adv_toggle,
            self.scan_btn, self.convert_btn, self.pause_btn, self.stop_btn,
            self.auto_open_chk, self.when_done_combo, self.open_output_btn,
            self.activity_toggle, self._log_filter_edit,
            self.export_log_btn, self.export_csv_btn,
            self.export_support_btn, self.clear_log_btn,
            self.history_btn, self.watch_folders_btn,
            self.manage_plugins_btn, self.more_btn,
        ]
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    def _sync_responsive_layout(self):
        if not hasattr(self, "workspace_splitter"):
            return
        compact = self.width() < 1120
        rail_compact = self.width() < 900
        if (
            getattr(self, "_compact_layout", None) == compact
            and getattr(self, "_rail_compact", None) == rail_compact
        ):
            return
        self._compact_layout = compact
        self._rail_compact = rail_compact
        self.nav_rail.setFixedWidth(72 if rail_compact else 214)
        self.nav_brand_title.setVisible(not rail_compact)
        self.nav_version.setVisible(not rail_compact)
        self.nav_privacy_label.setVisible(not rail_compact)
        self.nav_privacy_hint.setVisible(not rail_compact)
        self.nav_locale_combo.setVisible(not rail_compact)
        for button in self._nav_buttons.values():
            button.setText("" if rail_compact else str(button.property("fullText") or ""))
        self.workspace_splitter.setOrientation(
            Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal
        )
        self._sync_recipe_orientation()
        for object_name in ("historyPageSplitter", "watchPageSplitter", "pluginsPageSplitter", "toolsPageSplitter"):
            page_splitter = self.findChild(QSplitter, object_name)
            if page_splitter is not None:
                page_splitter.setOrientation(
                    Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal
                )
        self.summary_panel.setMinimumWidth(0 if compact else 272)
        self.summary_panel.setMaximumWidth(16777215 if compact else 360)
        self.summary_panel.setMinimumHeight(220 if compact else 0)
        self.summary_panel.setMaximumHeight(16777215 if compact else 240)
        self.log_container.setMaximumHeight(16777215 if compact else 240)
        has_scan = self._scan_result is not None and bool(self._scan_result.files)
        self.summary_empty.setVisible(not compact and not has_scan)
        self.summary_separator.setVisible(not compact)
        self.auto_open_chk.setVisible(False)
        self.when_done_label.setVisible(not compact)
        self.when_done_combo.setVisible(not compact)
        self.open_output_btn.setVisible(not compact)
        self.stats_frame.setVisible(
            not compact and has_scan
        )
        self.workspace_splitter.setSizes([420, 240] if compact else [820, 320])
        self.main_splitter.setSizes([500, 330] if compact else [590, 220])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_responsive_layout()

    def eventFilter(self, watched, event):
        if (event.type() == event.Type.Resize and watched is getattr(self, "_convert_viewport", None)) or (
            event.type() == event.Type.LayoutRequest and watched is getattr(self, "_convert_body", None)
        ):
            self._sync_recipe_orientation()
        elif event.type() in (event.Type.Resize, event.Type.Show) and watched is getattr(self, "_review_viewport", None):
            self._thumb_timer.start()
        return super().eventFilter(watched, event)

    def _sync_recipe_orientation(self):
        """Source and Output recipe side by side when both fit, else stacked.

        Decided from their real minimum widths, so a longer translation or a
        bigger font never pushes part of the recipe off to the right.
        """
        splitter = getattr(self, "recipe_splitter", None)
        viewport = getattr(self, "_convert_viewport", None)
        if splitter is None or viewport is None:
            return
        parts = [splitter.widget(index) for index in range(splitter.count())]
        needed = sum(part.minimumSizeHint().width() for part in parts)
        needed += splitter.handleWidth() * (len(parts) - 1) + 8  # the page's right margin
        side_by_side = splitter.orientation() == Qt.Orientation.Horizontal
        # Stacking changes the scroll bars, so the way back needs some room to spare.
        room = viewport.width() - (0 if side_by_side else 24)
        wanted = Qt.Orientation.Horizontal if needed <= room else Qt.Orientation.Vertical
        if splitter.orientation() != wanted:
            splitter.setOrientation(wanted)

    def _make_stat(self, value: str, label: str) -> QWidget:
        w = QFrame()
        w.setObjectName("statCard")
        w.setAccessibleName(label)
        w.setAccessibleDescription(self.tr("{}: {}").format(label, value))
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(1)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        val = QLabel(value)
        val.setObjectName("statValue")
        val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        val.setMinimumWidth(88)
        val.setMinimumHeight(22)
        lbl = QLabel(label)
        lbl.setObjectName("statLabel")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(val)
        lay.addWidget(lbl)
        w._val = val
        w._stat_label = label
        return w

    def _set_stat_value(self, card, value: str):
        card._val.setText(value)
        label = getattr(card, "_stat_label", card.accessibleName() or "Statistic")
        card.setAccessibleDescription(self.tr("{}: {}").format(label, value))

    def _toggle_advanced(self, checked: bool):
        self.adv_group.setVisible(checked)
        self.adv_toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        self.adv_toggle.setText(
            self.tr("Hide advanced encoding")
            if checked else self.tr("Advanced encoding    Naming, watermark, size target, limits")
        )

    def _toggle_batch_edits(self, checked: bool):
        self.edit_group.setVisible(checked)
        self.edit_toggle.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )
        self.edit_toggle.setText(
            self.tr("Hide batch edits") if checked else self.tr("Batch edits    No adjustments")
        )

    def _toggle_activity(self, checked: bool):
        self.log_body.setVisible(checked)
        self.activity_toggle.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )
        self.activity_toggle.setToolTip(
            self.tr("Hide activity details") if checked else self.tr("Show activity details")
        )

    def _toggle_filters(self, checked: bool):
        self.filter_group.setVisible(checked)
        self.filter_toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        self.filter_toggle.setText(
            self.tr("Hide input format filters")
            if checked else self.tr("Show input format filters    All common image formats")
        )

    def _toggle_review_table(self, checked: bool):
        self._review_table.setVisible(checked)
        self._review_toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        self._review_toggle.setText(
            self.tr("Hide scan review table") if checked else self.tr("Show scan review table")
        )

    def _populate_review_table(self, files: list[Path]):
        self._clear_review_table()
        files = list(files)
        self._review_table.setRowCount(len(files))
        self._thumb_loader = _ThumbnailLoader(wait_for_more=True)
        self._thumb_loader.thumbnail_ready.connect(self._on_thumbnail_ready)
        self._thumb_loader.start()
        self._review_fill = files
        self._fill_review_rows(self._review_fill_gen, 0)
        self._review_toggle.setVisible(True)
        self._review_toggle.setText(self.tr(
            "Hide scan review table ({} files)"
            if self._review_toggle.isChecked()
            else "Show scan review table ({} files)"
        ).format(len(files)))

    def _review_output_label(self) -> tuple[str, str]:
        fmt = self._fmt_values[self.fmt_combo.currentIndex()] if hasattr(self, "_fmt_values") else "auto"
        ext_map = {"jpeg": "JPEG", "png": "PNG", "webp": "WebP",
                   "avif": "AVIF", "tiff": "TIFF", "jxl": "JXL", "htj2k": "HTJ2K", "auto": "Auto"}
        return fmt, ext_map.get(fmt, fmt.upper())

    def _fill_review_rows(self, generation: int, start: int):
        """Add the next chunk of rows, so a long list never stalls the window."""
        if generation != self._review_fill_gen or self._review_fill is None:
            return
        files = self._review_fill
        fmt, out_label = self._review_output_label()
        end = min(start + REVIEW_FILL_CHUNK, len(files))
        for i in range(start, end):
            f = files[i]
            warnings = []
            suffix = f.suffix.lower()
            try:
                size = f.stat().st_size
            except OSError:
                size = 0
            if suffix in RAW_EXTS:
                warnings.append(self.tr("No EXIF passthrough (RAW)"))
            if suffix in QOI_EXTS:
                warnings.append(self.tr("No metadata (QOI)"))
            if suffix in (".bmp",):
                warnings.append(self.tr("No EXIF/XMP"))
            if suffix in (".ico", ".cur"):
                warnings.append(self.tr("No EXIF/XMP"))
            if fmt == "auto" and suffix in JPEG_EXTS | PNG_EXTS | WEBP_EXTS:
                warnings.append(self.tr("Same-format skip likely"))

            family = "?"
            for name, (exts, _avail) in FORMAT_FAMILIES.items():
                if suffix in exts:
                    family = name
                    break

            thumb_item = QTableWidgetItem()
            thumb_item.setData(Qt.ItemDataRole.UserRole, str(f))
            self._review_table.setItem(i, 0, thumb_item)
            self._thumb_items[str(f)] = thumb_item

            name_item = QTableWidgetItem(f.name)
            name_item.setToolTip(str(f))
            self._review_table.setItem(i, 1, name_item)

            fmt_item = QTableWidgetItem(family)
            self._review_table.setItem(i, 2, fmt_item)

            size_item = _SortKeyItem(_fmt_size(size))
            size_item.setData(Qt.ItemDataRole.UserRole, size)
            self._review_table.setItem(i, 3, size_item)

            out_item = QTableWidgetItem(out_label)
            self._review_table.setItem(i, 4, out_item)

            est_size = _estimate_output_size(size, fmt)
            est_item = _SortKeyItem(_fmt_size(est_size))
            est_item.setData(Qt.ItemDataRole.UserRole, est_size)
            self._review_table.setItem(i, 5, est_item)

            warn_text = "; ".join(warnings) if warnings else ""
            warn_item = QTableWidgetItem(warn_text)
            if warnings:
                warn_item.setForeground(QColor(CAT["yellow"]))
            self._review_table.setItem(i, 6, warn_item)

        if start == 0:
            self._thumb_timer.start()
        if end < len(files):
            QTimer.singleShot(0, functools.partial(self._fill_review_rows, generation, end))
            return
        self._review_fill = None
        self._review_table.setSortingEnabled(True)
        self._thumb_timer.start()

    def _clear_review_table(self):
        self._stop_thumbnails()
        self._review_fill_gen += 1
        self._review_fill = None
        self._thumb_items = {}
        self._review_table.setSortingEnabled(False)
        self._review_table.setRowCount(0)

    def _request_visible_thumbnails(self):
        table = self._review_table
        loader = self._thumb_loader
        if loader is None or not table.isVisible() or table.rowCount() == 0:
            return
        first = table.rowAt(0)
        if first < 0:
            return
        last = table.rowAt(table.viewport().height() - 1)
        if last < 0:
            last = table.rowCount() - 1
        wanted = []
        for row in range(first, min(last + 6, table.rowCount())):
            item = table.item(row, 0)
            if item is not None and item.icon().isNull():
                wanted.append(Path(item.data(Qt.ItemDataRole.UserRole)))
        loader.want(wanted)

    def _stop_thumbnails(self):
        """Stop loading thumbnails without waiting for a large image to finish.

        Qt ends the app when a running thread is deleted, so an old loader is
        kept until it's done.
        """
        self._old_loaders = [loader for loader in self._old_loaders if loader.isRunning()]
        loader, self._thumb_loader = self._thumb_loader, None
        if loader is not None:
            loader.stop()
            if loader.isRunning():
                self._old_loaders.append(loader)

    def _review_table_start_drag(self, supported_actions):
        from PyQt6.QtGui import QDrag
        from PyQt6.QtCore import QMimeData
        rows = set(idx.row() for idx in self._review_table.selectedIndexes())
        urls = []
        for row in sorted(rows):
            item = self._review_table.item(row, 1)
            if item:
                src_path = item.toolTip()
                dst = self._result_dst_by_src.get(src_path)
                if dst and dst.exists():
                    urls.append(QUrl.fromLocalFile(str(dst)))
        if urls:
            mime = QMimeData()
            mime.setUrls(urls)
            drag = QDrag(self._review_table)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.CopyAction)

    def _on_thumbnail_ready(self, path_str: str, qimage):
        if not path_str or qimage is None or qimage.isNull():
            return
        item = self._thumb_items.get(path_str)
        if item is not None:
            item.setIcon(QIcon(QPixmap.fromImage(qimage)))

    def _set_workflow_state(self, state: str, message: str | None = None, tone: str | None = None):
        next_tone = tone or WORKFLOW_TONE_BY_STATE.get(state.casefold(), "ready")
        if hasattr(self, "workflow_state"):
            self.workflow_state.setText(state)
            self.workflow_state.setProperty("tone", next_tone)
            if message:
                self.workflow_state.setAccessibleDescription(message)
                self.workflow_state.setStatusTip(message)
            _refresh_widget_style(self.workflow_state)
        if hasattr(self, "summary_headline"):
            headline = self.tr("No files scanned yet") if state.casefold() in {"ready", "ready to scan"} else state
            self.summary_headline.setText(headline)
            self.summary_headline.setProperty("tone", next_tone)
            self.summary_headline.setAccessibleDescription(message or state)
            if message:
                self.summary_detail.setText(message)
            _refresh_widget_style(self.summary_headline)
        if hasattr(self, "progress_label"):
            self.progress_label.setText(state)
            self.progress_label.setProperty("tone", next_tone)
            _refresh_widget_style(self.progress_label)
        if hasattr(self, "progress_bar"):
            self.progress_bar.setProperty("tone", next_tone)
            _refresh_widget_style(self.progress_bar)
        if message and hasattr(self, "status_bar"):
            self.status_bar.showMessage(message)

    def _show_background_color(self, _text: str = ""):
        """Show the typed color on the button beside it."""
        self._clear_line_error(self.background_edit)
        swatch = QPixmap(16, 16)
        try:
            swatch.fill(QColor(*_parse_color(_solid_color(self.background_edit.text() or "white"))))
        except ValueError:
            swatch.fill(Qt.GlobalColor.transparent)
        painter = QPainter(swatch)
        painter.setPen(QColor(CAT["overlay1"]))
        painter.drawRect(0, 0, 15, 15)
        painter.end()
        self.background_btn.setIcon(QIcon(swatch))

    def _pick_background(self):
        dialog = QColorDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(self.tr("JPEG background"))
        try:
            dialog.setCurrentColor(QColor(*_parse_color(_solid_color(self.background_edit.text() or "white"))))
        except ValueError:
            pass
        dialog.colorSelected.connect(lambda color: self.background_edit.setText(color.name()))
        dialog.open()

    def _set_line_error(self, widget, message: str):
        if self.adv_group.isAncestorOf(widget):
            self.adv_toggle.setChecked(True)
        widget.setProperty("validationState", "error")
        widget.setAccessibleDescription(message)
        widget.setStatusTip(message)
        _refresh_widget_style(widget)
        widget.setFocus()
        self._set_workflow_state(self.tr("Needs input"), message)

    def _clear_line_error(self, widget):
        if widget.property("validationState") == "error":
            widget.setProperty("validationState", "")
            widget.setAccessibleDescription("")
            widget.setStatusTip("")
            _refresh_widget_style(widget)

    def _show_notice(self, key: str, text: str, action: str = "", on_action=None):
        """Show a message under the page. A new one with the same key takes its place."""
        self._hide_notice(key)
        notice = _Notice(text, action, on_action, self.tr("Close"))
        self._notices[key] = notice
        self._notice_area.addWidget(notice)

    def _on_unexpected_error(self, error: str, log: str):
        if self._closing:
            return
        text = self.tr("Something went wrong, and the last action may not have finished. "
                       "If the app acts up, restart it.")
        if log:
            text += "\n" + self.tr("Details: {}").format(log)
        self._log(f"[ERROR] {error}")
        self._show_notice(
            "crash", text,
            self.tr("Open folder") if log else "",
            lambda: _open_path(str(Path(log).parent)),
        )

    def _hide_notice(self, key: str):
        notice = self._notices.pop(key, None)
        if notice is not None:
            notice.hide()
            self._notice_area.removeWidget(notice)
            notice.deleteLater()

    def _set_button_role(self, button, role: str):
        button.setObjectName(role)
        if button is self.scan_btn:
            button.setIcon(_create_line_icon(
                "scan", CAT["crust"] if role == "primaryBtn" else CAT["subtext1"]
            ))
        _refresh_widget_style(button)

    def _can_convert(self) -> bool:
        """True while the reviewed list still matches what's on the disk.

        After an in-place batch it doesn't. A second run would miss the files
        that moved and compress the replaced ones again.
        """
        scan = self._scan_result
        return scan is not None and bool(scan.files) and scan is not self._used_up_scan

    def _work_running(self) -> bool:
        return any(
            worker is not None and worker.isRunning()
            for worker in (
                self._worker, getattr(self, "_scanner", None), self._dedup_worker,
                self._undo_worker,
            )
        )

    def _follow_source(self, output: str):
        """Suggest an output folder, unless the user picked one."""
        if self.dst_edit.text().strip() in ("", self._suggested_output):
            self.dst_edit.setText(output)
        self._suggested_output = output

    def _on_source_text_changed(self, text: str):
        self._clear_line_error(self.src_edit)
        if self._work_running():
            return
        source = text.strip()
        self._follow_source(str(Path(source) / "converted") if source else "")
        if self._scan_result is None:
            return
        self._scan_result = None
        self.convert_btn.setEnabled(False)
        self.convert_btn.setText(self.tr("Convert batch"))
        self.convert_btn.setToolTip(self.tr("Scan a source folder to enable conversion"))
        self.dedup_btn.setEnabled(False)
        if hasattr(self, "_dedup_action"):
            self._dedup_action.setEnabled(False)
        self._clear_review_table()
        self._review_table.setVisible(False)
        self._review_toggle.setVisible(False)
        self.stats_frame.setVisible(False)
        self.progress_bar.setVisible(False)
        self.summary_empty.setVisible(not getattr(self, "_compact_layout", False))
        self._set_button_role(self.scan_btn, "primaryBtn")
        self._set_workflow_state(
            self.tr("Ready to scan"),
            self.tr("Source changed. Scan again to review matching images."),
        )

    def _set_conversion_busy(self, busy: bool):
        enabled = not busy
        for attr in [
            "src_edit", "src_btn", "recent_btn", "dst_edit", "dst_btn",
            "recursive_chk", "structure_chk", "inplace_chk",
            "fmt_combo", "_preset_btn", "quality_slider", "workers_spin",
            "meta_combo", "skip_existing_chk",
            "progressive_jpeg_chk", "jpegli_chk", "lossless_webp_chk", "resize_chk",
            "resize_combo", "resize_spin", "prefix_edit", "suffix_edit",
            "chroma_chk", "srgb_chk", "tiff_comp_combo", "png_level_spin",
            "filter_toggle", "adv_toggle", "template_edit", "dpi_spin", "avif_speed_spin",
            "avif_codec_combo", "frames_combo", "tone_map_combo", "icc_edit",
            "watermark_edit", "canvas_edit", "canvas_bg_edit",
            "background_edit", "background_btn",
            "exclude_edit", "max_file_size_edit",
            "xmp_sidecar_chk", "keep_dates_chk", "recompress_chk", "only_if_smaller_chk",
            "only_if_smaller_spin", "target_kb_spin", "target_psnr_spin", "png_lossy_chk",
            "paste_btn", "manage_plugins_btn", "watch_folders_btn", "history_btn",
            "shell_btn", "dedup_btn", "more_btn",
            "auto_open_chk", "when_done_combo",
            "export_support_btn",
        ]:
            w = getattr(self, attr, None)
            if w is not None:
                w.setEnabled(enabled)
        if hasattr(self, "verify_quality_chk"):
            self.target_ssim2_spin.setEnabled(enabled and self._ssim2_ready)
            self.verify_quality_chk.setEnabled(enabled and self._verify_ready)
        for chk in getattr(self, "_format_filters", {}).values():
            if chk.property("decoderAvailable") is False:
                chk.setEnabled(False)
            else:
                chk.setEnabled(enabled)
        if self.inplace_chk.isChecked() and enabled:
            self.dst_edit.setEnabled(False)
            self.dst_btn.setEnabled(False)
            self.structure_chk.setEnabled(False)
        if enabled:
            self.resize_combo.setEnabled(self.resize_chk.isChecked())
            self.resize_spin.setEnabled(self.resize_chk.isChecked())
            self.only_if_smaller_spin.setEnabled(self.only_if_smaller_chk.isChecked())
            has_scan = self._scan_result is not None and bool(self._scan_result.files)
            self.dedup_btn.setEnabled(has_scan)
            if hasattr(self, "_dedup_action"):
                self._dedup_action.setEnabled(has_scan)

    def _log(self, msg: str):
        line = msg if msg else "​"
        self._log_lines.append(line)
        if len(self._log_lines) > 5000:
            self._log_lines = self._log_lines[-5000:]
        filt = self._log_filter_edit.text().lower() if hasattr(self, "_log_filter_edit") else ""
        if not filt or filt in line.lower():
            self.log_view.appendPlainText(line)

    def _apply_log_filter(self, text: str):
        filt = text.lower()
        self.log_view.clear()
        count = 0
        for line in self._log_lines:
            if not filt or filt in line.lower():
                self.log_view.appendPlainText(line)
                count += 1
        if filt and count == 0:
            self.log_view.setPlaceholderText(self.tr('No log lines match "{}".').format(text))
        else:
            self.log_view.setPlaceholderText(self.tr("Scan a source folder to see matching files, warnings, and conversion results."))

    def _open_plugin_trust(self):
        self._select_workspace_page("plugins")

    def _open_watch_folders(self):
        self._select_workspace_page("watch")

    def _open_batch_history(self):
        self._select_workspace_page("history")

    def _open_shell_integration(self):
        self._select_workspace_page("tools")

    def _check_duplicates(self):
        if (
            not self._scan_result
            or not self._scan_result.files
            or self._work_running()
        ):
            return
        self._log("[dedup] Scanning for near-duplicate images...")
        self._dedup_worker = _DedupWorker(list(self._scan_result.files))
        self._dedup_worker.progress.connect(self._on_dedup_progress)
        self._dedup_worker.finished_scan.connect(self._on_dedup_finished)
        self._set_conversion_busy(True)
        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.stop_btn.setToolTip(self.tr("Stop the similar-image scan"))
        self.pause_btn.setEnabled(False)
        self.run_controls_container.setVisible(True)
        self.progress_bar.setMaximum(max(1, len(self._scan_result.files)))
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(self.tr("Finding similar images..."))
        self.progress_bar.setVisible(True)
        self._set_workflow_state(
            self.tr("Finding similar"),
            self.tr("Comparing image fingerprints..."),
            "active",
        )
        self._dedup_worker.start()

    def _on_dedup_progress(self, current: int, total: int):
        self.progress_bar.setMaximum(max(1, total))
        self.progress_bar.setValue(min(current, total))
        self.progress_label.setText(self.tr("Compared {} of {}").format(current, total))
        self.status_bar.showMessage(self.tr("Finding similar images... {}/{}").format(current, total))

    def _on_dedup_finished(self, dupes, error: str, cancelled: bool):
        worker = self._dedup_worker
        self._dedup_worker = None
        if worker is not None:
            worker.wait()  # Qt ends the app when a running thread is deleted
            worker.deleteLater()

        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip(self.tr("Available while a conversion is running"))
        self.pause_btn.setEnabled(False)
        self.run_controls_container.setVisible(False)
        self._set_conversion_busy(False)
        self.scan_btn.setEnabled(True)
        self.convert_btn.setEnabled(self._can_convert())
        self.progress_bar.setMaximum(100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)

        if cancelled:
            self._log("[dedup] Similar-image scan cancelled.")
            self._set_workflow_state(
                self.tr("Ready to convert"),
                self.tr("Similar-image scan cancelled; the reviewed batch is unchanged."),
            )
            return
        if error:
            self._log(f"[dedup] Error: {error}")
            self._set_workflow_state(
                self.tr("Ready to convert"),
                self.tr("Similar-image scan failed; the reviewed batch is unchanged."),
                "warning",
            )
            return
        if not dupes:
            self._log("[dedup] No near-duplicates found.")
            self._set_workflow_state(
                self.tr("Ready to convert"),
                self.tr("No near-duplicates found in the reviewed batch."),
            )
            return
        groups = _dedup_groups(dupes)
        self._log(f"[dedup] Found {len(dupes)} pair(s) in {len(groups)} group(s).")
        dialog = DuplicateReviewDialog(groups, self)
        result = _exec_dialog_and_delete(dialog)
        skip_set = set(dialog.skip_set)
        if result == QDialog.DialogCode.Accepted and skip_set:
            pre = len(self._scan_result.files)
            self._scan_result.files = [
                f for f in self._scan_result.files if f not in skip_set
            ]
            removed = pre - len(self._scan_result.files)
            self._scan_result.total_size = sum(
                _size_or_zero(f) for f in self._scan_result.files
            )
            self._set_stat_value(self.stat_files, str(len(self._scan_result.files)))
            self._set_stat_value(self.stat_size, _fmt_size(self._scan_result.total_size))
            remaining = len(self._scan_result.files)
            self.convert_btn.setText(self.tr(
                "Convert {} image" if remaining == 1 else "Convert {} images"
            ).format(remaining))
            self._populate_review_table(self._scan_result.files)
            self._log(f"[dedup] Skipped {removed} near-duplicate(s); "
                      f"{len(self._scan_result.files)} files remain.")

    # ── Drag & Drop ──
    def dragEnterEvent(self, event: QDragEnterEvent):
        if self._work_running():
            event.ignore()
            return
        if event.mimeData().hasUrls():
            supported = get_supported_extensions()
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_dir() or (p.is_file() and p.suffix.lower() in supported):
                        self._accept_as_copy(event)
                        self.drop_zone.setProperty("dragActive", True)
                        _refresh_widget_style(self.drop_zone)
                        return

    def dragMoveEvent(self, event):
        if self._work_running():
            event.ignore()
            return
        if event.mimeData().hasUrls():
            self._accept_as_copy(event)

    @staticmethod
    def _accept_as_copy(event):
        """Accept a drag as a copy. After a move, Explorer deletes the dragged files."""
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event):
        self.drop_zone.setProperty("dragActive", False)
        _refresh_widget_style(self.drop_zone)

    def dropEvent(self, event: QDropEvent):
        if self._work_running():
            event.ignore()
            return
        self.drop_zone.setProperty("dragActive", False)
        _refresh_widget_style(self.drop_zone)
        if self._take_paths(_local_paths(event.mimeData())):
            self._accept_as_copy(event)

    def _take_paths(self, paths: list[Path]) -> bool:
        """Use dropped or pasted files as the batch, or a folder as the source."""
        folder = next((path for path in paths if path.is_dir()), None)
        if folder is not None:
            self.src_edit.setText(str(folder))
            self._add_recent_dir(str(folder))
            self._log(f"Source folder: {folder}")
            self._set_workflow_state(
                self.tr("Ready to scan"),
                self.tr("Source folder selected. Scan it to review matching images."),
            )
            return True
        supported = get_supported_extensions()
        files = sorted({
            path for path in paths if path.is_file() and path.suffix.lower() in supported
        })
        if len(files) < len(paths):
            self._log(f"[WARN] {len(paths) - len(files)} of {len(paths)} files can't be converted")
        if not files:
            return False
        self._use_files(files, _common_parent_for_paths([path.parent for path in files]))
        return True

    def _use_files(self, files: list[Path], source: Path):
        """Make these files the reviewed batch, the way a finished scan does."""
        # Changing the source clears the last scan, so that comes first.
        self.src_edit.setText(str(source))
        self._on_scan_done(ScanResult(
            files=files, total_size=sum(_size_or_zero(path) for path in files), elapsed=0,
        ))

    # ── Clipboard paste ──
    def _paste_clipboard(self):
        if self._work_running():
            return
        clipboard = QApplication.clipboard()
        # Files copied in a file manager come first. Some apps add a picture
        # or an icon of them, which has less in it than the file.
        if self._take_paths(_local_paths(clipboard.mimeData())):
            return
        img = clipboard.image()
        if img.isNull():
            self._log("[PASTE] No image found on clipboard.")
            self._set_workflow_state(self.tr("No image"), self.tr("Clipboard does not contain an image."))
            return
        tmp_dir = USER_CACHE_DIR / "clipboard"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        _remove_old_files(tmp_dir, "clipboard_*.png", days=1)
        ts = int(time.time() * 1000)
        tmp_path = tmp_dir / f"clipboard_{ts}.png"
        try:
            saved = bool(img.save(str(tmp_path), "PNG"))
        except Exception as exc:
            saved = False
            save_error = str(exc)
        else:
            save_error = "QImage.save returned false" if not saved else "saved file was not created"
        if not saved or _size_or_zero(tmp_path) <= 0:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            message = self.tr("Could not save clipboard image: {}.").format(save_error)
            self._log(f"[PASTE] {message}")
            self._set_workflow_state(self.tr("Paste failed"), message, "warning")
            return
        # Next to the source would be a hidden folder of this app.
        self.inplace_chk.setChecked(False)
        self._use_files([tmp_path], tmp_dir)
        self._follow_source(str(_pictures_dir()))
        self._log(f"[PASTE] Pasted clipboard image as {tmp_path.name}")

    # ── Log context menu ──
    def _on_log_context_menu(self, pos):
        menu = QMenu(self)
        copy_sel = menu.addAction(self.tr("Copy selection"))
        copy_sel.setEnabled(self.log_view.textCursor().hasSelection())
        copy_sel.triggered.connect(self.log_view.copy)

        copy_all = menu.addAction(self.tr("Copy all"))
        copy_all.triggered.connect(lambda: QApplication.clipboard().setText(self.log_view.toPlainText()))

        menu.addSeparator()

        open_loc = menu.addAction(self.tr("Open file location"))
        open_loc.setEnabled(self._last_ok_dst is not None)
        open_loc.triggered.connect(
            lambda: _open_path(str(self._last_ok_dst.parent)) if self._last_ok_dst else None
        )

        # Drag converted file to Explorer / Finder. Constructs the drag
        # object on click; user has to click + drag in a single gesture.
        # Pure Qt would require a more complex QDrag flow; the menu action
        # gives users a working alternative that doesn't require GUI tests.
        if self._last_ok_dst is not None:
            menu.addSeparator()
            copy_dst_path = menu.addAction(self.tr("Copy output path"))
            copy_dst_path.triggered.connect(
                lambda: QApplication.clipboard().setText(str(self._last_ok_dst))
            )
            reveal_dst = menu.addAction(self.tr("Reveal output in file manager"))
            reveal_dst.triggered.connect(
                lambda: _open_path(str(self._last_ok_dst.parent))
            )

        menu.exec(self.log_view.mapToGlobal(pos))

    # ── Presets ──
    def _populate_preset_menu(self):
        self._preset_menu.clear()
        for name in list_presets():
            self._preset_menu.addAction(name, lambda n=name: self._apply_preset(n))

    def _apply_preset(self, name: str):
        preset = list_presets().get(name)
        if not preset:
            return
        _apply_preset_to_gui_controls(self, preset)
        self._current_preset_name = name
        self._preset_btn.setText(self.tr("Preset: {}").format(name))
        self._log(f"Preset applied: {name}")

    # ── In-place toggle ──
    def _on_inplace_toggled(self, checked: bool):
        self.dst_edit.setEnabled(not checked)
        self.dst_btn.setEnabled(not checked)
        self.structure_chk.setEnabled(not checked)
        if checked:
            self.dst_edit.setPlaceholderText(self.tr("In-place mode writes next to each source"))
            self._set_workflow_state(self.tr("In-place mode"), self.tr(
                "Each source moves to the {} once its output has been checked."
            ).format(TRASH_NAME))
        else:
            self.dst_edit.setPlaceholderText(self.tr("Default: source/converted"))
            has_scan = self._scan_result is not None and bool(self._scan_result.files)
            state = self.tr("Ready to convert") if has_scan else self.tr("Ready to scan")
            self._set_workflow_state(state, self.tr("Output folder mode restored."))

    # ── Browse ──
    def _browse_source(self):
        d = QFileDialog.getExistingDirectory(self, self.tr("Select Source Directory"),
                                             self.src_edit.text() or str(Path.home()))
        if d:
            self.src_edit.setText(d)
            self._add_recent_dir(d)
            self._set_workflow_state(self.tr("Ready to scan"), self.tr("Source folder selected. Scan it to review matching images."))

    def _browse_output(self):
        d = QFileDialog.getExistingDirectory(self, self.tr("Select Output Directory"),
                                             self.dst_edit.text() or str(Path.home()))
        if d:
            self.dst_edit.setText(d)
            self._set_workflow_state(self.tr("Ready to scan"), self.tr("Output folder selected. Scan the source when ready."))

    # ── Format filter ──
    def _get_enabled_extensions(self) -> set[str]:
        """Build extension set from checked format filter checkboxes."""
        exts = set()
        for name, chk in self._format_filters.items():
            if chk.isChecked() and chk.isEnabled():
                family_exts, _ = FORMAT_FAMILIES[name]
                exts |= family_exts
        return exts

    # ── Recent directories ──
    def _add_recent_dir(self, path: str):
        """Add a directory to the recent list (max 10, deduplicated)."""
        remember = self.settings.value("remember_recent_folders", True)
        if remember not in {True, "true", "1", 1}:
            return
        candidate = os.path.normpath(os.path.expanduser(str(path).strip()))
        candidate_key = os.path.normcase(os.path.abspath(candidate))
        recent = self._get_recent_dirs()
        recent = [
            existing for existing in recent
            if os.path.normcase(os.path.abspath(os.path.normpath(existing))) != candidate_key
        ]
        recent.insert(0, candidate)
        self.settings.setValue("recent_dirs", json.dumps(recent[:10]))

    def _get_recent_dirs(self) -> list[str]:
        raw = self.settings.value("recent_dirs", "[]")
        try:
            parsed = raw if isinstance(raw, list) else json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        recent = []
        seen: set[str] = set()
        for value in parsed:
            if not isinstance(value, str) or not value.strip():
                continue
            path = os.path.normpath(os.path.expanduser(value.strip()))
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            recent.append(path)
        return recent[:10]

    def _populate_recent_menu(self):
        self._recent_menu.clear()
        recent = self._get_recent_dirs()
        if not recent:
            action = self._recent_menu.addAction(self.tr("No recent directories"))
            action.setEnabled(False)
        else:
            for path in recent:
                action = self._recent_menu.addAction(path)
                action.triggered.connect(lambda checked, p=path: self._set_source_dir(p))

    def _set_source_dir(self, path: str):
        self.src_edit.setText(path)
        self._log(f"Source set from recent: {path}")

    # ── Format-dependent controls ──
    def _on_format_changed(self, idx: int):
        """Show/hide format-specific controls based on selected output format."""
        # idx: 0=Auto, 1=JPEG, 2=PNG, 3=WebP, 4=AVIF, 5=TIFF, 6=JPEG XL
        is_auto = idx == 0
        is_jpeg = idx == 1
        is_png = idx == 2
        is_webp = idx == 3
        is_avif = idx == 4
        is_tiff = idx == 5
        is_jxl = idx == 6
        values = getattr(self, "_fmt_values", ())
        is_htj2k = 0 <= idx < len(values) and values[idx] == "htj2k"

        # Quality slider: JPEG, WebP, AVIF, JXL, HTJ2K, Auto
        show_quality = is_auto or is_jpeg or is_webp or is_avif or is_jxl or is_htj2k
        self.quality_desc_label.setVisible(show_quality)
        self.quality_slider.setVisible(show_quality)
        self.quality_label.setVisible(show_quality)

        # Quality label text
        if is_jpeg:
            self.quality_desc_label.setText(self.tr("JPEG quality"))
        elif is_webp:
            self.quality_desc_label.setText(self.tr("WebP quality"))
        elif is_avif:
            self.quality_desc_label.setText(self.tr("AVIF quality"))
        elif is_jxl:
            self.quality_desc_label.setText(self.tr("JXL quality"))
        elif is_htj2k:
            self.quality_desc_label.setText(self.tr("HTJ2K quality"))
        else:
            self.quality_desc_label.setText(self.tr("Quality"))

        # Chroma subsampling: JPEG, Auto
        self.chroma_chk.setVisible(is_auto or is_jpeg)

        # Progressive JPEG and the Jpegli encoder: JPEG, Auto
        self.progressive_jpeg_chk.setVisible(is_auto or is_jpeg)
        self.jpegli_chk.setVisible(is_auto or is_jpeg)

        # Only JPEG has nowhere to put transparency.
        for widget in (self.background_label, self.background_edit, self.background_btn):
            widget.setVisible(is_auto or is_jpeg)

        # Lossless WebP: WebP or Auto (Auto can select WebP for transparent sources)
        self.lossless_webp_chk.setVisible(is_webp or is_auto)

        # TIFF compression: TIFF only
        self.tiff_comp_label.setVisible(is_tiff)
        self.tiff_comp_combo.setVisible(is_tiff)

        # PNG compression: PNG only
        self.png_level_label.setVisible(is_png)
        self.png_level_spin.setVisible(is_png)

        # AVIF speed + codec: AVIF only
        if hasattr(self, "avif_speed_label"):
            self.avif_speed_label.setVisible(is_avif)
            self.avif_speed_spin.setVisible(is_avif)
            self.avif_codec_label.setVisible(is_avif)
            self.avif_codec_combo.setVisible(is_avif)

        self._refresh_review_table_format()

    def _refresh_review_table_format(self):
        if not hasattr(self, "_review_table") or self._review_table.rowCount() == 0:
            return
        fmt, out_label = self._review_output_label()
        for row in range(self._review_table.rowCount()):
            out_item = self._review_table.item(row, 4)
            if out_item:
                out_item.setText(out_label)
            size_item = self._review_table.item(row, 3)
            est_item = self._review_table.item(row, 5)
            if size_item and est_item:
                orig_size = size_item.data(Qt.ItemDataRole.UserRole) or 0
                est = _estimate_output_size(orig_size, fmt)
                est_item.setText(_fmt_size(est))
                est_item.setData(Qt.ItemDataRole.UserRole, est)

    # ── Resize controls ──
    def _keep_one_quality_target(self, changed, value):
        if value <= 0:
            return
        for spin in self._quality_target_spins:
            if spin is not changed and spin.value() > 0:
                spin.setValue(0)

    def _gui_quality_mode(self) -> tuple[str, float] | None:
        for mode, spin in (
            ("target-kb", self.target_kb_spin),
            ("target-psnr", self.target_psnr_spin),
            ("target-ssimulacra2", self.target_ssim2_spin),
        ):
            if spin.value() > 0:
                return mode, float(spin.value())
        return None

    def _gui_strip_fields(self) -> frozenset[str]:
        idx = self.meta_combo.currentIndex()
        if idx == 0:
            return frozenset()
        if idx == 1:
            return frozenset({"gps"})
        if idx == 2:
            return frozenset({"gps", "device"})
        return frozenset({"all"})

    def _on_resize_toggled(self, checked: bool):
        self.resize_combo.setEnabled(checked)
        self.resize_spin.setEnabled(checked)

    def _on_resize_mode_changed(self, idx: int):
        if idx == 0:  # Max Dimension
            self.resize_spin.setRange(100, 10000)
            self.resize_spin.setSuffix(" px")
            if self.resize_spin.value() < 100:
                self.resize_spin.setValue(1920)
        else:  # Scale
            self.resize_spin.setRange(1, 500)
            self.resize_spin.setSuffix(" %")
            if self.resize_spin.value() > 500:
                self.resize_spin.setValue(50)

    # ── Log controls ──
    def _export_log(self):
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr("Export log"), str(Path.home() / "imgconverter_log.txt"),
            self.tr("Text Files (*.txt);;All Files (*)")
        )
        if path:
            try:
                _write_text_atomic(Path(path), self.log_view.toPlainText(), encoding="utf-8")
            except OSError as e:
                self._log(f"[ERROR] Could not export log: {e}")
                self._set_workflow_state(self.tr("Export failed"), self.tr("Choose a writable folder and try again."))
                return
            self._log(f"Log exported to {path}")

    def _json_report(self) -> dict:
        batch = getattr(self, "_last_batch", None) or {}
        results = self._results
        ok = sum(1 for r in results if r.success and not r.skipped)
        skipped = sum(1 for r in results if r.skipped)
        return build_json_report(
            results,
            input_dir=batch.get("input"), output_dir=batch.get("output"),
            fmt=batch.get("format", "auto"), backend="pillow",
            quality=batch.get("quality"), workers=batch.get("workers"),
            total=len(results), ok=ok, skipped=skipped, failed=len(results) - ok - skipped,
            cancelled=bool(batch.get("cancelled")),
            elapsed=float(batch.get("elapsed") or sum(r.elapsed for r in results)),
        )

    def _export_csv(self):
        """Export conversion results as a CSV or JSON report."""
        if not self._results:
            self._log("[ERROR] No conversion results to export.")
            self._set_workflow_state(self.tr("No report"), self.tr("Run a conversion before exporting a report."))
            return
        path, chosen = QFileDialog.getSaveFileName(
            self, self.tr("Export report"), str(Path.home() / "imgconverter_report.csv"),
            self.tr("CSV Files (*.csv);;JSON Files (*.json);;All Files (*)")
        )
        if path and (path.lower().endswith(".json") or "*.json" in (chosen or "")):
            text = json.dumps(self._json_report(), indent=2, default=str) + "\n"
            try:
                _write_text_atomic(Path(path), text, encoding="utf-8")
            except OSError as e:
                self._log(f"[ERROR] Could not export JSON report: {e}")
                self._set_workflow_state(self.tr("Export failed"), self.tr("Choose a writable folder and try again."))
                return
            _update_batch_history_artifact(self._last_history_id, "report", Path(path))
            self._log(f"JSON report exported to {path}")
        elif path:
            import csv
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(["Source", "Output", "Status", "Size Before", "Size After",
                             "Delta", "Elapsed (s)", "Metadata", "Warnings"])
            for r in self._results:
                status = "OK" if r.success else ("SKIP" if r.skipped else "FAIL")
                delta = r.size_before - r.size_after if r.success else 0
                writer.writerow([
                    str(r.src), str(r.dst or ""), status,
                    r.size_before, r.size_after, delta,
                    f"{r.elapsed:.3f}",
                    json.dumps(r.metadata_report, sort_keys=True),
                    "; ".join(r.warnings) if r.warnings else "",
                ])
            try:
                _write_text_atomic(Path(path), buffer.getvalue(), encoding="utf-8")
            except OSError as e:
                self._log(f"[ERROR] Could not export CSV report: {e}")
                self._set_workflow_state(self.tr("Export failed"), self.tr("Choose a writable folder and try again."))
                return
            _update_batch_history_artifact(self._last_history_id, "report", Path(path))
            self._log(f"CSV report exported to {path}")

    def _support_settings_snapshot(self) -> dict[str, object]:
        fmt = self._fmt_values[self.fmt_combo.currentIndex()] if hasattr(self, "_fmt_values") else "auto"
        return {
            "format": fmt,
            "quality": self.quality_slider.value(),
            "workers": self.workers_spin.value(),
            "recursive": self.recursive_chk.isChecked(),
            "preserve_structure": self.structure_chk.isChecked(),
            "in_place": self.inplace_chk.isChecked(),
            "skip_existing": self.skip_existing_chk.isChecked(),
            "metadata_mode": ["preserve_all", "strip_gps", "strip_gps_device", "strip_all"][self.meta_combo.currentIndex()],
            "advanced_expanded": self.adv_toggle.isChecked(),
            "resize_enabled": self.resize_chk.isChecked(),
            "resize_mode": "max_dim" if self.resize_combo.currentIndex() == 0 else "scale",
            "resize_value": self.resize_spin.value(),
            "frames": ["first", "all", "animate"][self.frames_combo.currentIndex()],
            "tone_map": ["none", "reinhard", "hable", "clip"][self.tone_map_combo.currentIndex()],
            "avif_codec": ["auto", "aom", "rav1e", "svt"][self.avif_codec_combo.currentIndex()],
            "avif_speed": self.avif_speed_spin.value(),
            "max_pixels": self.max_pixels_spin.value(),
            "max_decoded_bytes": _parse_size_spec(self.max_decoded_bytes_edit.text())
            or DEFAULT_MAX_DECODED_BYTES,
            "max_frames": self.max_frames_spin.value(),
            "max_decode_seconds": self.max_decode_seconds_spin.value(),
            "png_level": self.png_level_spin.value(),
            "tiff_compression": ["none", "lzw", "deflate"][self.tiff_comp_combo.currentIndex()],
            "xmp_sidecar": self.xmp_sidecar_chk.isChecked(),
            "no_keep_dates": not self.keep_dates_chk.isChecked(),
            "recompress": self.recompress_chk.isChecked(),
            "png_lossy": self.png_lossy_chk.isChecked(),
            "only_if_smaller": (
                float(self.only_if_smaller_spin.value())
                if self.only_if_smaller_chk.isChecked()
                else None
            ),
            "target_kb": float(self.target_kb_spin.value()) if self.target_kb_spin.value() > 0 else None,
            "target_psnr": self.target_psnr_spin.value() or None,
            "target_ssimulacra2": self.target_ssim2_spin.value() or None,
            "verify_quality": self.verify_quality_chk.isChecked(),
            "filters": {
                ext: chk.isChecked()
                for ext, chk in sorted(getattr(self, "_format_filters", {}).items())
            },
        }

    def _batch_history_options_snapshot(self) -> dict[str, object]:
        snapshot = dict(self._support_settings_snapshot())
        snapshot.update({
            "prefix_set": bool(self.prefix_edit.text()),
            "suffix_set": bool(self.suffix_edit.text()),
            "template_set": bool(self.template_edit.text()),
            "watermark": bool(self.watermark_edit.text()),
            "canvas": self.canvas_edit.text() or None,
            "icc": "sRGB" if self.icc_edit.text().strip().lower() == "srgb"
                   else ("custom" if self.icc_edit.text().strip() else None),
        })
        return snapshot

    def _export_support_bundle(self):
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr("Export support bundle"), str(Path.home() / "imgconverter_support.zip"),
            self.tr("Zip Files (*.zip);;All Files (*)")
        )
        if not path:
            return
        try:
            written = export_support_bundle(
                Path(path),
                settings_snapshot=self._support_settings_snapshot(),
                recent_log=self.log_view.toPlainText(),
            )
            _update_batch_history_artifact(self._last_history_id, "support_bundle", written)
            self._log(f"Support bundle exported to {written}")
            self._set_workflow_state(self.tr("Support bundle exported"), self.tr("Redacted diagnostics were saved."))
        except OSError as e:
            self._log(f"[ERROR] Support bundle export failed: {e}")
            self._set_workflow_state(self.tr("Export failed"), self.tr("Support bundle could not be written."))

    def _clear_log(self):
        self._log_lines.clear()
        self._log_filter_edit.clear()
        self.log_view.clear()
        self._update_title()

    # ── Scan ──
    def _scan(self):
        if self._work_running():
            return
        src = self.src_edit.text().strip()
        if not src or not Path(src).is_dir():
            self._log("[ERROR] Please select a valid source directory.")
            self._set_line_error(self.src_edit, self.tr("Select a valid source folder before scanning."))
            return

        enabled_exts = self._get_enabled_extensions()
        if not enabled_exts:
            self._log("[ERROR] No input formats selected in the filter panel.")
            self._set_workflow_state(self.tr("Needs input"), self.tr("Select at least one available input format."))
            return

        exclude_patterns = _split_patterns(self.exclude_edit.text())
        max_file_size_text = self.max_file_size_edit.text().strip()
        max_file_size = _parse_size_spec(max_file_size_text)
        if max_file_size_text and max_file_size is None:
            self._log(f"[ERROR] Invalid max file size: {max_file_size_text}")
            self._set_line_error(self.max_file_size_edit, self.tr("Use a size like 500MB, 2GB, or leave it blank."))
            return

        self._update_title()
        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self._clear_review_table()
        self._review_toggle.setVisible(False)
        self._set_workflow_state(self.tr("Scanning"), self.tr("Scanning source folder..."))
        self.summary_empty.setVisible(False)
        self.stats_frame.setVisible(not getattr(self, "_compact_layout", False))
        self.progress_bar.setVisible(True)
        self._log(f"[SCAN] {src}")

        if exclude_patterns:
            self._log(f"[FILTER] Excluding: {', '.join(exclude_patterns)}")
        if max_file_size is not None:
            self._log(f"[FILTER] Skipping files larger than {_fmt_size(max_file_size)}")

        self._set_conversion_busy(True)
        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self._scanner = ScanWorker(
            src,
            self.recursive_chk.isChecked(),
            enabled_exts,
            exclude_patterns=exclude_patterns,
            max_file_size=max_file_size,
        )
        self._scanner.log.connect(self._log)
        self._scanner.scan_progress.connect(self._on_scan_progress)
        self._scanner.scan_done.connect(self._on_scan_done)
        self.progress_bar.setMaximum(0)
        self.progress_bar.setFormat(self.tr("Scanning..."))
        self._scanner.start()

    def _on_scan_progress(self, count: int, total_size: int, directory: str, dir_count: int):
        try:
            rel = str(Path(directory).relative_to(self.src_edit.text().strip()))
            if rel == ".":
                rel = Path(directory).name
        except ValueError:
            rel = directory
        self._set_stat_value(self.stat_files, str(count))
        self._set_stat_value(self.stat_size, _fmt_size(total_size))
        self.summary_detail.setText(self.tr(
            "{} file found so far · {}" if count == 1 else "{} files found so far · {}"
        ).format(count, _fmt_size(total_size)))
        self.progress_label.setText(self.tr("Scanning · {} found").format(count))
        self._log(self.tr(
            "  {}/ — {} file" if dir_count == 1 else "  {}/ — {} files"
        ).format(rel, dir_count))
        self.status_bar.showMessage(self.tr(
            "Scanning... {} files found ({})"
        ).format(count, _fmt_size(total_size)))

    def _on_scan_done(self, result: ScanResult):
        self._scan_result = result
        if result.missing:
            self._log(f"[WARN] {_missing_note(result.missing)}")
        self._set_conversion_busy(False)
        self.scan_btn.setEnabled(True)
        self.progress_bar.setMaximum(100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setVisible(False)

        self._set_stat_value(self.stat_files, str(len(result.files)))
        self._set_stat_value(self.stat_size, _fmt_size(result.total_size))

        if result.files:
            self.summary_empty.setVisible(False)
            self.stats_frame.setVisible(not getattr(self, "_compact_layout", False))
            self._set_button_role(self.scan_btn, "secondaryBtn")
            self.convert_btn.setEnabled(True)
            self.convert_btn.setText(self.tr(
                "Convert {} image" if len(result.files) == 1 else "Convert {} images"
            ).format(len(result.files)))
            self.convert_btn.setToolTip(self.tr("Start the reviewed batch with the current output recipe"))
            self._update_title("scanned", count=len(result.files))
            # Count by format family
            ext_counts: dict[str, int] = {}
            for f in result.files:
                s = f.suffix.lower()
                if s in JPEG_EXTS:
                    ext_counts["JPEG"] = ext_counts.get("JPEG", 0) + 1
                elif s in PNG_EXTS:
                    ext_counts["PNG"] = ext_counts.get("PNG", 0) + 1
                elif s in HEIC_EXTS:
                    ext_counts["HEIC"] = ext_counts.get("HEIC", 0) + 1
                elif s in AVIF_EXTS:
                    ext_counts["AVIF"] = ext_counts.get("AVIF", 0) + 1
                elif s in WEBP_EXTS:
                    ext_counts["WebP"] = ext_counts.get("WebP", 0) + 1
                elif s in JXL_EXTS:
                    ext_counts["JXL"] = ext_counts.get("JXL", 0) + 1
                elif s in RAW_EXTS:
                    ext_counts["RAW"] = ext_counts.get("RAW", 0) + 1
                elif s in TIFF_EXTS:
                    ext_counts["TIFF"] = ext_counts.get("TIFF", 0) + 1
                elif s in BMP_EXTS:
                    ext_counts["BMP"] = ext_counts.get("BMP", 0) + 1
                elif s in JP2_EXTS:
                    ext_counts["JP2"] = ext_counts.get("JP2", 0) + 1
                elif s in QOI_EXTS:
                    ext_counts["QOI"] = ext_counts.get("QOI", 0) + 1
                elif s in ICO_EXTS:
                    ext_counts["ICO"] = ext_counts.get("ICO", 0) + 1
                elif s in GIF_EXTS:
                    ext_counts["GIF"] = ext_counts.get("GIF", 0) + 1
            breakdown = ", ".join(f"{v} {k}" for k, v in sorted(ext_counts.items(), key=lambda x: -x[1]))
            self._log(f"Breakdown: {breakdown}")
            self.progress_bar.setFormat(self.tr("Ready to convert"))
            self._set_workflow_state(
                self.tr("Ready to convert"),
                self.tr("Found {} files ({}). Ready to convert.").format(
                    len(result.files), _fmt_size(result.total_size)
                )
            )
            self._populate_review_table(result.files)
            self.dedup_btn.setEnabled(True)
            self.dedup_btn.setToolTip(self.tr("Review near-duplicate images before conversion"))
            if hasattr(self, "_dedup_action"):
                self._dedup_action.setEnabled(True)
        else:
            self.summary_empty.setVisible(not getattr(self, "_compact_layout", False))
            self.stats_frame.setVisible(False)
            self._set_button_role(self.scan_btn, "primaryBtn")
            self.convert_btn.setEnabled(False)
            self.convert_btn.setText(self.tr("Convert batch"))
            self.convert_btn.setToolTip(self.tr("Scan a source folder to enable conversion"))
            self.dedup_btn.setEnabled(False)
            if hasattr(self, "_dedup_action"):
                self._dedup_action.setEnabled(False)
            self._update_title()
            src = self.src_edit.text().strip()
            if src and not Path(src).is_dir():
                self.progress_bar.setFormat(self.tr("Source folder missing"))
                self._set_workflow_state(self.tr("No files"), self.tr("Source folder no longer exists."))
                self._log(f"[ERROR] Source folder no longer exists: {src}")
            else:
                self.progress_bar.setFormat(self.tr("No files found"))
                self._set_workflow_state(self.tr("No files"), self.tr("No supported image files found with the current filters."))
                self._log("[INFO] No supported image files found. Check the source folder and input format filters.")
                self.filter_toggle.setChecked(True)

    def _gui_edit_values(self) -> dict[str, object]:
        """Return GUI editing values using the same stacking rules as the CLI."""
        preset_name = self.edit_preset_combo.currentData() or ""
        preset = ADJUST_PRESETS.get(str(preset_name), {})

        def _num(field: str, lo: int, hi: int) -> int:
            value = int(getattr(self, f"{field}_spin").value())
            value += int(preset.get(field, 0) or 0)
            return max(lo, min(hi, value))

        tint = self.tint_edit.text().strip() or preset.get("tint") or None
        canvas = _parse_canvas(self.canvas_edit.text())
        social_name = self.social_combo.currentData() or ""
        if canvas is None and social_name:
            canvas = SOCIAL_PRESETS.get(str(social_name))
        return {
            "brightness": _num("brightness", -100, 100),
            "contrast": _num("contrast", -100, 100),
            "saturation": _num("saturation", -100, 100),
            "sharpness": _num("sharpness", 0, 100),
            "blur": max(0.0, min(20.0, float(self.blur_spin.value()))),
            "hue": _num("hue", 0, 360),
            "grayscale": self.grayscale_chk.isChecked() or bool(preset.get("grayscale", False)),
            "sepia": self.sepia_chk.isChecked() or bool(preset.get("sepia", False)),
            "invert": self.invert_chk.isChecked() or bool(preset.get("invert", False)),
            "vignette": _num("vignette", 0, 100),
            "grain": _num("grain", 0, 100),
            "tint": tint,
            "border_width": int(self.border_width_spin.value()),
            "border_color": self.border_color_edit.text().strip() or "#ffffff",
            "canvas": canvas,
            "adjust_preset": str(preset_name) or None,
            "social": str(social_name) or None,
        }

    # ── Convert ──
    def _convert(self):
        if self._work_running():
            return
        if not self._can_convert():
            return

        in_place = self.inplace_chk.isChecked()

        if in_place:
            dst = self.src_edit.text().strip()
        else:
            dst = self.dst_edit.text().strip()
            if not dst:
                src = self.src_edit.text().strip()
                dst = str(Path(src) / "converted")
                self.dst_edit.setText(dst)
            try:
                Path(dst).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._log(f"[ERROR] Could not create output folder: {exc}")
                self._set_line_error(self.dst_edit, self.tr("Could not create output folder: {}.").format(exc))
                return

        # Source/output overlap guard
        src_resolved = Path(self.src_edit.text().strip()).resolve()
        dst_resolved = Path(dst).resolve()
        if not in_place and dst_resolved == src_resolved:
            self._log("[ERROR] Output directory is the same as source directory. Use a subfolder or enable in-place mode.")
            self.scan_btn.setEnabled(True)
            self.convert_btn.setEnabled(True)
            self._set_line_error(self.dst_edit, self.tr("Choose a different output folder or enable in-place mode."))
            return
        if not in_place and dst_resolved != src_resolved:
            try:
                if dst_resolved.is_relative_to(src_resolved):
                    self._log("[WARN] Output directory is inside the source directory. This is fine for most workflows.")
            except (ValueError, TypeError):
                pass

        fmt = self._fmt_values[self.fmt_combo.currentIndex()] if hasattr(self, "_fmt_values") else "auto"

        max_decoded_bytes_text = self.max_decoded_bytes_edit.text().strip()
        max_decoded_bytes = _parse_size_spec(max_decoded_bytes_text)
        if max_decoded_bytes is None or max_decoded_bytes <= 0:
            self._log(f"[ERROR] Invalid decoded byte budget: {max_decoded_bytes_text}")
            self._set_line_error(
                self.max_decoded_bytes_edit,
                self.tr("Use a positive size like 512MB, 2GB, or leave it at the default."),
            )
            return
        colors = []
        if fmt in ("auto", "jpeg"):
            colors.append((self.background_edit, "white", _solid_color))
        if self._gui_edit_values()["canvas"]:
            colors.append((self.canvas_bg_edit, "transparent", _parse_color))
        for box, default, read in colors:
            try:
                read(box.text().strip() or default)
            except ValueError as exc:
                self._log(f"[ERROR] {exc}")
                self._set_line_error(box, self.tr("Use a color name like white, or #RRGGBB."))
                return
        # Disk space pre-check
        try:
            estimated = _estimate_output_size(self._scan_result.total_size, fmt)
            disk = shutil.disk_usage(dst)
            if estimated > disk.free:
                self._log(
                    f"[ERROR] Not enough disk space. Estimated output: {_fmt_size(estimated)}, "
                    f"available: {_fmt_size(disk.free)}"
                )
                self.scan_btn.setEnabled(True)
                self.convert_btn.setEnabled(True)
                self._set_workflow_state(self.tr("Blocked"), self.tr("Not enough disk space for the estimated output."))
                return
            if estimated > disk.free * 0.8:
                self._log(
                    f"[WARN] Estimated output ({_fmt_size(estimated)}) exceeds 80% of "
                    f"available disk space ({_fmt_size(disk.free)})"
                )
        except (OSError, ValueError):
            pass  # Network drives or unmounted paths may not support disk_usage

        opts = self._gui_convert_options(fmt, in_place, max_decoded_bytes)
        # The settings on screen go with the batch, so they're back after a crash.
        self._save_state()
        files = self._scan_result.files
        if self._resumable and set(self._resumable[1]) <= set(files):
            _delete_batch_journal(self._resumable[0])
        self._start_batch(
            files, Path(dst), opts, self.workers_spin.value(),
            ["first", "all", "animate"][self.frames_combo.currentIndex()],
        )

    def _gui_convert_options(self, fmt: str, in_place: bool, max_decoded_bytes: int) -> ConvertOptions:
        resize_mode = "none"
        if self.resize_chk.isChecked():
            resize_mode = "max_dim" if self.resize_combo.currentIndex() == 0 else "scale"
        edit_values = self._gui_edit_values()
        return ConvertOptions(
            fmt=fmt,
            jpeg_quality=self.quality_slider.value(),
            preserve_metadata=self.meta_combo.currentIndex() != 3,
            preserve_structure=self.structure_chk.isChecked(),
            base_dir=Path(self.src_edit.text().strip()),
            in_place=in_place,
            skip_existing=self.skip_existing_chk.isChecked(),
            resize_mode=resize_mode,
            resize_value=self.resize_spin.value(),
            prefix=self.prefix_edit.text(),
            suffix=self.suffix_edit.text(),
            lossless_webp=self.lossless_webp_chk.isChecked(),
            progressive_jpeg=self.progressive_jpeg_chk.isChecked(),
            jpegli=self.jpegli_chk.isChecked() and self.jpegli_chk.isEnabled(),
            chroma_subsampling=self.chroma_chk.isChecked(),
            convert_to_srgb=self.srgb_chk.isChecked(),
            tiff_compression=["none", "lzw", "deflate"][self.tiff_comp_combo.currentIndex()],
            png_compress_level=self.png_level_spin.value(),
            name_template=self.template_edit.text() or None,
            only_if_smaller_pct=float(self.only_if_smaller_spin.value()) if self.only_if_smaller_chk.isChecked() else None,
            dpi=(self.dpi_spin.value(), self.dpi_spin.value()) if self.dpi_spin.value() > 0 else None,
            icc_override=self.icc_edit.text() or None,
            emit_xmp_sidecar=self.xmp_sidecar_chk.isChecked(),
            keep_dates=self.keep_dates_chk.isChecked(),
            recompress_lossless=self.recompress_chk.isChecked(),
            quality_mode=self._gui_quality_mode(),
            watermark=self.watermark_edit.text() or None,
            canvas=edit_values["canvas"],
            canvas_bg=self.canvas_bg_edit.text().strip() or "transparent",
            background=self.background_edit.text().strip() or "white",
            tone_map=["none", "reinhard", "hable", "clip"][self.tone_map_combo.currentIndex()],
            avif_speed=self.avif_speed_spin.value(),
            avif_codec=["auto", "aom", "rav1e", "svt"][self.avif_codec_combo.currentIndex()],
            png_lossy=self.png_lossy_chk.isChecked(),
            max_pixels=self.max_pixels_spin.value(),
            max_decoded_bytes=max_decoded_bytes,
            max_frames=self.max_frames_spin.value(),
            max_decode_seconds=self.max_decode_seconds_spin.value(),
            strip_fields=self._gui_strip_fields(),
            brightness=edit_values["brightness"],
            contrast=edit_values["contrast"],
            saturation=edit_values["saturation"],
            sharpness=edit_values["sharpness"],
            blur=edit_values["blur"],
            hue=edit_values["hue"],
            grayscale=edit_values["grayscale"],
            sepia=edit_values["sepia"],
            invert=edit_values["invert"],
            vignette=edit_values["vignette"],
            grain=edit_values["grain"],
            tint=edit_values["tint"],
            border_width=edit_values["border_width"],
            border_color=edit_values["border_color"],
        )

    def _open_compare(self, src: Path):
        def options_for(quality: int) -> ConvertOptions:
            fmt = self._fmt_values[self.fmt_combo.currentIndex()] if hasattr(self, "_fmt_values") else "auto"
            budget = _parse_size_spec(self.max_decoded_bytes_edit.text().strip()) or DEFAULT_MAX_DECODED_BYTES
            return replace(
                self._gui_convert_options(fmt, False, budget),
                jpeg_quality=quality, quality_mode=None, in_place=False, skip_existing=False,
                preserve_structure=False, base_dir=None, name_template=None, prefix="", suffix="",
                only_if_smaller_pct=None, emit_xmp_sidecar=False, keep_dates=False,
            )

        if self._compare_dialog is not None:
            self._compare_dialog.close()
        self._compare_dialog = CompareDialog(src, options_for, self.quality_slider.value(), self)
        self._compare_dialog.show()

    def _compare_review_row(self, row: int):
        item = self._review_table.item(row, 0)
        if item is not None and item.data(Qt.ItemDataRole.UserRole):
            self._open_compare(Path(item.data(Qt.ItemDataRole.UserRole)))

    def _review_table_menu(self, pos):
        row = self._review_table.rowAt(pos.y())
        if row < 0:
            return
        menu = QMenu(self)
        menu.addAction(self.tr("Compare before and after"), lambda: self._compare_review_row(row))
        menu.exec(self._review_table.viewport().mapToGlobal(pos))

    def _offer_resume(self):
        """Offer the newest batch that stopped before it was done."""
        self._hide_notice("resume")
        self._resumable = _unfinished_window_batch()
        if self._resumable is None:
            return
        path, files = self._resumable
        self._show_notice(
            "resume",
            self.tr(
                "{} image from an earlier batch wasn't converted." if len(files) == 1
                else "{} images from an earlier batch weren't converted."
            ).format(len(files)),
            self.tr("Resume {} file" if len(files) == 1 else "Resume {} files").format(len(files)),
            lambda: self._resume_batch(path),
        )
        self._notices["resume"].close_btn.clicked.connect(lambda _checked=False: self._forget_batch(path))

    def _forget_batch(self, path: Path):
        _delete_batch_journal(path)
        self._offer_resume()

    def _resume_batch(self, path: Path):
        """Convert what a stopped batch left, with the settings it was started with."""
        if self._work_running():
            return
        journal = _load_batch_journal(path) or {}
        try:
            job = journal["job"]
            opts = _options_from_job(job["options"])
            source, output = Path(job["source"]), Path(job["output"])
            workers, frames = int(job["workers"]), str(job["frames"])
            if not opts.in_place:
                output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._log(f"[ERROR] Could not create output folder: {exc}")
            self._set_workflow_state(
                self.tr("Blocked"), self.tr("Could not create output folder: {}.").format(exc),
            )
            return
        except (KeyError, TypeError, ValueError) as exc:
            self._log(f"[ERROR] The stopped batch can't be read: {exc}")
            self._forget_batch(path)
            return
        files = _journal_files_left(journal)
        self._use_files(files, source)
        if not opts.in_place:
            self.dst_edit.setText(str(output))
        self._start_batch(files, output, opts, workers, frames, resume_from=path)

    def _start_batch(self, files: list[Path], output: Path, opts: ConvertOptions,
                     workers: int, frames: str, resume_from: Path | None = None):
        try:
            _configure_heif_security_limit(opts.max_pixels)
        except Exception as exc:
            self._log(f"[WARN] Could not configure HEIF pixel limit: {exc}")
        self._run_output = output
        self._results = []
        self._result_dst_by_src = {}
        self._last_ok_dst = None
        self._last_history_id = None
        self._ok_count = 0
        self._skip_count = 0
        self._fail_count = 0
        self._saved_bytes = 0
        self._convert_start_time = time.perf_counter()
        self._paused_total = 0.0
        self._pause_start = 0.0
        self.progress_bar.setValue(0)
        self.progress_bar.setMaximum(len(files))
        self.progress_bar.setVisible(True)
        self._set_stat_value(self.stat_done, "0")
        self._set_stat_value(self.stat_skipped, "0")
        self._set_stat_value(self.stat_failed, "0")
        self._set_stat_value(self.stat_saved, "0 B")
        # Reset stat colors to default green for new batch
        self.stat_done._val.setStyleSheet(STAT_VALUE_STYLE)
        self.stat_skipped._val.setStyleSheet(STAT_VALUE_STYLE)
        self.stat_failed._val.setStyleSheet(STAT_VALUE_STYLE)
        self.stat_saved._val.setStyleSheet(STAT_VALUE_STYLE)

        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.stop_btn.setToolTip(self.tr("Stop after current in-flight work finishes"))
        self.pause_btn.setEnabled(True)
        self.pause_btn.setToolTip(self.tr("Pause after current in-flight work finishes"))
        self.run_controls_container.setVisible(True)
        self.pause_btn.setText(self.tr("Pause"))
        self.open_output_btn.setEnabled(False)
        self._set_conversion_busy(True)
        self._set_workflow_state(self.tr("Converting"), self.tr("Converting batch..."))

        if opts.in_place:
            self._log(
                "In-place mode: converted files are saved next to the originals, and the "
                f"originals move to the {TRASH_NAME}"
            )

        self._hide_notice("undo")
        self._hide_notice("resume")
        self._worker = ConvertWorker(
            files=files,
            output_dir=output,
            opts=opts,
            workers=workers,
            frames=frames,
            resume_from=resume_from,
        )
        self._worker.verify_quality = self.verify_quality_chk.isChecked()
        self._worker.log.connect(self._log)
        self._worker.progress.connect(self._on_progress)
        self._worker.current_file.connect(self._on_current_file)
        self._worker.file_done.connect(self._on_file_done)
        self._worker.finished_all.connect(self._on_convert_done)
        self._worker.finished.connect(self._on_conversion_thread_finished)
        self._worker.start()

    def _on_progress(self, current, total):
        self.progress_bar.setValue(current)
        self.progress_label.setText(self.tr("{} of {} completed").format(current, total))
        self._update_title("converting", current=current, total=total)
        self._set_taskbar_progress(current, total)
        elapsed = time.perf_counter() - self._convert_start_time - self._paused_total
        if current > 0 and elapsed > 0 and current < total:
            speed = current / elapsed
            rate = elapsed / current
            remaining = (total - current) * rate
            self.status_bar.showMessage(
                self.tr("Converting... {}/{} -- {} files/sec -- Elapsed: {} -- ETA: {}").format(
                    current, total, f"{speed:.1f}", _fmt_eta(elapsed), _fmt_eta(remaining)
                )
            )
        else:
            self.status_bar.showMessage(self.tr("Converting... {}/{}").format(current, total))

    def _on_current_file(self, filename: str):
        display = filename if len(filename) <= 72 else f"{filename[:34]}...{filename[-34:]}"
        self._file_display_name = display
        self._file_start_time = time.monotonic()
        self._file_timer.stop()
        self._file_timer.start()
        self.progress_bar.setTextVisible(True)
        self.progress_label.setText(self.tr("Converting · {}").format(display))

    def _update_file_elapsed(self):
        elapsed = time.monotonic() - self._file_start_time
        if elapsed >= 2.0:
            self.progress_bar.setFormat(self.tr("%p% - {} — {:.1f}s").format(
                self._file_display_name, elapsed
            ))

    def _on_file_done(self, result: ConvertResult):
        self._file_timer.stop()
        display = result.src.name if len(result.src.name) <= 72 else f"{result.src.name[:34]}...{result.src.name[-34:]}"
        self.progress_label.setText(self.tr("Completed · {}").format(display))
        self._results.append(result)
        if result.success and result.dst:
            self._last_ok_dst = result.dst
            self._result_dst_by_src[str(result.src)] = result.dst

        # Disk-full auto-stop: check structured error_code (locale-independent).
        import errno as _errno
        _is_disk_full = (
            not result.success and not result.skipped
            and (result.error_code == _errno.ENOSPC
                 or result.error_code == getattr(_errno, "EDQUOT", None))
        )
        if _is_disk_full:
            self._log(f"[ERROR] Disk full detected on {result.src.name} — stopping batch.")
            if self._worker:
                self._worker.stop()

        if result.skipped:
            self._skip_count += 1
        elif result.success:
            self._ok_count += 1
            self._saved_bytes += result.size_before - result.size_after
        else:
            self._fail_count += 1

        self._set_stat_value(self.stat_done, str(self._ok_count))
        if self._ok_count:
            self.stat_done._val.setStyleSheet(STAT_SUCCESS_STYLE)
        self._set_stat_value(self.stat_skipped, str(self._skip_count))
        if self._skip_count:
            self.stat_skipped._val.setStyleSheet(f"color: {CAT['yellow']}; {_STAT_FONT}")
        self._set_stat_value(self.stat_failed, str(self._fail_count))
        if self._fail_count:
            self.stat_failed._val.setStyleSheet(f"color: {CAT['red']}; {_STAT_FONT}")
        self._set_stat_value(self.stat_saved, _fmt_size(abs(self._saved_bytes)))
        if self._saved_bytes > 0:
            self.stat_saved._val.setStyleSheet(STAT_SUCCESS_STYLE)
        elif self._saved_bytes == 0:
            self.stat_saved._val.setStyleSheet(STAT_VALUE_STYLE)
        else:
            self.stat_saved._val.setStyleSheet(f"color: {CAT['peach']}; {_STAT_FONT}")

    def _play_completion_sound(self):
        """Play a platform-specific notification sound."""
        try:
            system = platform.system()
            if system == "Windows":
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            elif system == "Darwin":
                subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
            else:
                subprocess.Popen(["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"])
        except Exception:
            pass

    def _on_convert_done(self, results):
        self._file_timer.stop()
        self._fold_open_pause_span()
        _restore_process_priority()
        cancelled = bool(self._worker and self._worker._stop_event.is_set())
        if self._worker is not None:
            self._last_batch = {
                "input": self._worker.opts.base_dir,
                "output": self._worker.output_dir,
                "format": self._worker.opts.fmt,
                "quality": self._worker.opts.jpeg_quality,
                "workers": self._worker.workers,
                "cancelled": cancelled,
                "elapsed": time.perf_counter() - self._convert_start_time - self._paused_total,
            }
        in_place = [
            r for r in results
            if r.src_deleted or r.src_replaced or (r.src_kept_reason and r.written)
        ]
        self.scan_btn.setEnabled(True)
        if in_place:
            self._used_up_scan = self._scan_result
        self.convert_btn.setEnabled(self._can_convert())
        if in_place:
            self.convert_btn.setToolTip(self.tr("Scan the source again to convert more"))
        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip(self.tr("Available while a conversion is running"))
        self.pause_btn.setEnabled(False)
        self.pause_btn.setToolTip(self.tr("Available while a conversion is running"))
        self.run_controls_container.setVisible(False)
        self.pause_btn.setText(self.tr("Pause"))
        self.open_output_btn.setEnabled(self._last_ok_dst is not None)
        self.open_output_btn.setToolTip(
            self.tr("Open the output folder")
            if self.open_output_btn.isEnabled()
            else self.tr("No output was produced by this batch")
        )
        self._set_conversion_busy(False)
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setVisible(True)

        ok = sum(1 for r in results if r.success)
        skipped = sum(1 for r in results if r.skipped)
        fail = sum(1 for r in results if not r.success and not r.skipped)
        trashed = sum(1 for r in results if r.src_deleted or r.src_replaced)
        kept = sum(1 for r in results if r.src_kept_reason)
        total_time = sum(r.elapsed for r in results)
        wall_time = time.perf_counter() - self._convert_start_time - self._paused_total
        saved = sum(r.size_before - r.size_after for r in results if r.success)

        parts = [self.tr("{} converted").format(ok)]
        if skipped:
            parts.append(self.tr("{} skipped").format(skipped))
        if fail:
            parts.append(self.tr("{} failed").format(fail))
        if trashed:
            parts.append(self.tr("{} originals in the {}").format(trashed, TRASH_NAME))
        if kept:
            parts.append(self.tr("{} originals kept").format(kept))
        summary = self.tr(
            "{}: {}. Space {}: {}. Wall time: {} ({} processing)"
        ).format(
            self.tr("Stopped") if cancelled else self.tr("Done"),
            ", ".join(parts),
            self.tr("saved") if saved >= 0 else self.tr("added"),
            _fmt_size(abs(saved)),
            _fmt_eta(wall_time),
            f"{total_time:.1f}s",
        )
        self._log(f"\n{'='*60}")
        self._log(summary)
        self._log(f"{'='*60}")
        if cancelled:
            self._set_workflow_state(self.tr("Stopped"), summary)
        elif fail and ok == 0:
            self._set_workflow_state(self.tr("Failed"), summary)
        elif fail:
            self._set_workflow_state(self.tr("Partial failure"), summary)
        else:
            self._set_workflow_state(self.tr("Complete"), summary)

        if in_place:
            self._show_notice(
                "undo",
                self.tr(
                    "{} image converted in place." if len(in_place) == 1
                    else "{} images converted in place."
                ).format(len(in_place)),
                self.tr("Undo"),
                lambda: self._undo_batch(in_place),
            )
        self._offer_resume()

        history_record = _build_batch_history_record(
            surface="gui",
            results=list(results),
            options=self._batch_history_options_snapshot(),
            preset_name=self._current_preset_name,
            wall_seconds=wall_time,
        )
        history_ok, history_error = _append_batch_history(history_record)
        if history_ok:
            self._last_history_id = str(history_record["id"])
            self._log(f"[history] Recorded batch session {self._last_history_id}.")
        else:
            self._last_history_id = None
            self._log(f"[WARN] Could not record batch history: {history_error}")

        # All-files-failed escalation — warn user prominently when nothing converted.
        total_attempted = ok + fail + skipped
        if not cancelled and ok == 0 and fail > 0 and total_attempted > 0:
            tray_icon = QSystemTrayIcon.MessageIcon.Critical
            QMessageBox.warning(
                self, self.tr("Conversion Failed"),
                self.tr(
                    "All {} file failed to convert.\n\nCheck the log panel for error details."
                    if fail == 1
                    else "All {} files failed to convert.\n\nCheck the log panel for error details."
                ).format(fail),
            )
        else:
            tray_icon = QSystemTrayIcon.MessageIcon.Information

        # System tray notification
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.show()
            tray_summary = self.tr("{} converted, {} failed").format(ok, fail)
            if skipped:
                tray_summary += self.tr(", {} skipped").format(skipped)
            self._tray.showMessage(
                self.tr("ImgConverter — Conversion Complete"),
                tray_summary,
                tray_icon,
                5000,
            )
            QTimer.singleShot(6000, self._tray.hide)

        self._update_title("done", ok=ok, fail=fail)
        self._play_completion_sound()
        self._clear_taskbar_progress()
        if self.auto_open_chk.isChecked() and self._last_ok_dst is not None:
            self._open_output()
        self._save_state()

        when_done_idx = self.when_done_combo.currentIndex()
        if when_done_idx > 0 and not cancelled and fail == 0:
            action = ["nothing", "close", "sleep", "shutdown"][when_done_idx]
            if action in ("sleep", "shutdown"):
                action_label = self.tr(action.title())
                countdown = QMessageBox(self)
                countdown.setIcon(QMessageBox.Icon.Warning)
                countdown.setWindowTitle(self.tr("ImgConverter — {} in 30 seconds").format(action_label))
                countdown.setText(self.tr(
                    "System will {} in 30 seconds.\nClick Cancel to abort."
                ).format(action_label))
                countdown.setStandardButtons(QMessageBox.StandardButton.Cancel)
                countdown.setDefaultButton(QMessageBox.StandardButton.Cancel)
                _remaining = [30]
                _cancelled = [False]
                def _tick():
                    _remaining[0] -= 1
                    if _remaining[0] <= 0:
                        _timer.stop()
                        countdown.accept()
                    else:
                        countdown.setText(self.tr(
                            "System will {} in {} seconds.\nClick Cancel to abort."
                        ).format(action_label, _remaining[0]))
                def _on_cancel(btn):
                    _cancelled[0] = True
                    _timer.stop()
                    countdown.reject()
                countdown.buttonClicked.connect(_on_cancel)
                _timer = QTimer(self)
                _timer.timeout.connect(_tick)
                _timer.start(1000)
                _exec_dialog_and_delete(countdown)
                _timer.stop()
                if not _cancelled[0]:
                    _execute_when_done(action)
            elif action == "close":
                QTimer.singleShot(500, QApplication.instance().quit)

    def _undo_batch(self, results: list[ConvertResult]):
        """Put the originals of an in-place batch back."""
        if self._work_running():
            return
        self._hide_notice("undo")
        self._undoing = results
        self._undo_worker = _UndoWorker(results)
        self._undo_worker.progress.connect(self._on_undo_progress)
        self._undo_worker.undone.connect(self._on_undone)
        self._undo_worker.finished.connect(self._on_conversion_thread_finished)
        self._set_conversion_busy(True)
        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self.progress_bar.setMaximum(len(results))
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self._set_workflow_state(
            self.tr("Undoing"), self.tr("Putting the originals back..."), "active",
        )
        self._undo_worker.start()

    def _on_undo_progress(self, current: int, total: int):
        self.progress_bar.setValue(current)
        self.progress_label.setText(self.tr("{} of {} completed").format(current, total))

    def _on_undone(self, back: list, problems: list):
        self._set_conversion_busy(False)
        self.scan_btn.setEnabled(True)
        self.convert_btn.setEnabled(self._can_convert())
        self.progress_bar.setVisible(False)
        for result in back:
            self._result_dst_by_src.pop(str(result.src), None)
            if self._last_ok_dst in result.written:
                self._last_ok_dst = None
        self.open_output_btn.setEnabled(self._last_ok_dst is not None)
        if len(back) == len(self._undoing):
            self._used_up_scan = None
            self.convert_btn.setEnabled(self._can_convert())
        done = {id(result) for result in back}
        left = [
            result for result in self._undoing
            if id(result) not in done and result.src_trash_path and result.src_trash_path.exists()
        ]
        if left:
            self._show_notice(
                "undo",
                self.tr(
                    "{} original isn't back yet." if len(left) == 1
                    else "{} originals aren't back yet."
                ).format(len(left)),
                self.tr("Try again"),
                lambda: self._undo_batch(left),
            )
        self._log(f"[UNDO] {len(back)} in-place conversions undone")
        for problem in problems:
            self._log(f"[WARN] {problem}")
        message = self.tr(
            "{} original is back." if len(back) == 1 else "{} originals are back."
        ).format(len(back))
        if problems:
            message += " " + self.tr("{} need attention. The activity log has the details.").format(
                len(problems)
            )
        self._set_workflow_state(
            self.tr("Undone"), message, "warning" if problems else "success",
        )

    def _on_conversion_thread_finished(self):
        """Finish a close request after the executor has fully shut down."""
        if self._deferred_close:
            self._deferred_close = False
            self.close()

    def _stop(self):
        if self._dedup_worker and self._dedup_worker.isRunning():
            self._dedup_worker.stop()
            self.stop_btn.setEnabled(False)
            self._set_workflow_state(
                self.tr("Stopping"),
                self.tr("Stopping the similar-image scan..."),
                "warning",
            )
            return
        if self._worker:
            self._fold_open_pause_span()
            self._worker.stop()
            self.stop_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.pause_btn.setText(self.tr("Pause"))
            self._set_workflow_state(self.tr("Stopping"), self.tr("Stopping after the current file finishes..."))

    def _toggle_pause(self):
        if not self._worker:
            return
        if self._worker.is_paused:
            self._worker.resume()
            self._fold_open_pause_span()
            self.pause_btn.setText(self.tr("Pause"))
            self._set_workflow_state(self.tr("Converting"), self.tr("Resumed batch conversion..."))
        else:
            self._worker.pause()
            self._pause_start = time.perf_counter()
            self._file_timer.stop()
            self.pause_btn.setText(self.tr("Resume"))
            self._set_workflow_state(self.tr("Paused"), self.tr("Conversion paused. Click Resume to continue."))

    def _fold_open_pause_span(self):
        """Account for a pause that is still open when a batch stops or finishes."""
        if self._pause_start:
            self._paused_total += max(0.0, time.perf_counter() - self._pause_start)
            self._pause_start = 0.0

    def _open_output(self):
        if self._run_output:
            path = str(self._run_output)
        elif self.inplace_chk.isChecked():
            path = self.src_edit.text().strip()
        else:
            path = self.dst_edit.text().strip()
        if path and Path(path).exists():
            _open_path(path)

    # ── State persistence ──
    def _save_state(self):
        if not self._settings_schema_supported:
            return
        self.settings.setValue("settings_version", SETTINGS_SCHEMA)
        # A pasted picture waits in a folder of this app. Don't start there next time.
        pasted = Path(self.src_edit.text().strip() or ".") == USER_CACHE_DIR / "clipboard"
        self.settings.setValue("src", "" if pasted else self.src_edit.text())
        # Only a folder the user picked is worth keeping. The other follows the source.
        suggested = self.dst_edit.text().strip() == self._suggested_output
        self.settings.setValue("dst", "" if suggested else self.dst_edit.text())
        self.settings.setValue("fmt", self.fmt_combo.currentIndex())
        self.settings.setValue("quality", self.quality_slider.value())
        self.settings.setValue("workers", self.workers_spin.value())
        self.settings.setValue("recursive", self.recursive_chk.isChecked())
        self.settings.setValue("structure", self.structure_chk.isChecked())
        self.settings.setValue("metadata_mode", self.meta_combo.currentIndex())
        self.settings.setValue("skip_existing", self.skip_existing_chk.isChecked())
        self.settings.setValue("progressive_jpeg", self.progressive_jpeg_chk.isChecked())
        self.settings.setValue("jpegli", self.jpegli_chk.isChecked())
        self.settings.setValue("lossless_webp", self.lossless_webp_chk.isChecked())
        self.settings.setValue("resize_enabled", self.resize_chk.isChecked())
        self.settings.setValue("resize_mode", self.resize_combo.currentIndex())
        self.settings.setValue("resize_value", self.resize_spin.value())
        self.settings.setValue("prefix", self.prefix_edit.text())
        self.settings.setValue("suffix", self.suffix_edit.text())
        self.settings.setValue("chroma_subsampling", self.chroma_chk.isChecked())
        self.settings.setValue("convert_to_srgb", self.srgb_chk.isChecked())
        self.settings.setValue("tiff_compression", self.tiff_comp_combo.currentIndex())
        self.settings.setValue("png_compress_level", self.png_level_spin.value())
        # strip_metadata persisted as metadata_mode combo index now
        self.settings.setValue("auto_open_output", self.auto_open_chk.isChecked())
        # Power actions are deliberately per-run; never carry Close/Sleep/
        # Shutdown into a future session. The same goes for in-place mode.
        self.settings.setValue("when_done", 0)
        self.settings.remove("inplace")
        self.settings.setValue("template", self.template_edit.text())
        self.settings.setValue("dpi", self.dpi_spin.value())
        self.settings.setValue("avif_speed", self.avif_speed_spin.value())
        self.settings.setValue("avif_codec", self.avif_codec_combo.currentIndex())
        self.settings.setValue("frames_mode", self.frames_combo.currentIndex())
        self.settings.setValue("tone_map", self.tone_map_combo.currentIndex())
        self.settings.setValue("icc_override", self.icc_edit.text())
        self.settings.setValue("watermark", self.watermark_edit.text())
        self.settings.setValue("canvas", self.canvas_edit.text())
        self.settings.setValue("canvas_bg", self.canvas_bg_edit.text())
        self.settings.setValue("background", self.background_edit.text())
        self.settings.setValue("exclude", self.exclude_edit.text())
        self.settings.setValue("max_file_size", self.max_file_size_edit.text())
        self.settings.setValue("max_pixels", self.max_pixels_spin.value())
        self.settings.setValue("max_decoded_bytes", self.max_decoded_bytes_edit.text())
        self.settings.setValue("max_frames", self.max_frames_spin.value())
        self.settings.setValue("max_decode_seconds", self.max_decode_seconds_spin.value())
        self.settings.setValue("xmp_sidecar", self.xmp_sidecar_chk.isChecked())
        self.settings.setValue("keep_dates", self.keep_dates_chk.isChecked())
        self.settings.setValue("recompress", self.recompress_chk.isChecked())
        self.settings.setValue("only_if_smaller_enabled", self.only_if_smaller_chk.isChecked())
        self.settings.setValue("only_if_smaller_pct", self.only_if_smaller_spin.value())
        self.settings.setValue("target_kb", self.target_kb_spin.value())
        self.settings.setValue("target_psnr", self.target_psnr_spin.value())
        self.settings.setValue("target_ssimulacra2", self.target_ssim2_spin.value())
        self.settings.setValue("verify_quality", self.verify_quality_chk.isChecked())
        self.settings.setValue("png_lossy", self.png_lossy_chk.isChecked())
        self.settings.setValue("edit_preset", self.edit_preset_combo.currentData() or "")
        self.settings.setValue("social_canvas", self.social_combo.currentData() or "")
        self.settings.setValue("edit_brightness", self.brightness_spin.value())
        self.settings.setValue("edit_contrast", self.contrast_spin.value())
        self.settings.setValue("edit_saturation", self.saturation_spin.value())
        self.settings.setValue("edit_sharpness", self.sharpness_spin.value())
        self.settings.setValue("edit_blur", self.blur_spin.value())
        self.settings.setValue("edit_hue", self.hue_spin.value())
        self.settings.setValue("edit_grayscale", self.grayscale_chk.isChecked())
        self.settings.setValue("edit_sepia", self.sepia_chk.isChecked())
        self.settings.setValue("edit_invert", self.invert_chk.isChecked())
        self.settings.setValue("edit_vignette", self.vignette_spin.value())
        self.settings.setValue("edit_grain", self.grain_spin.value())
        self.settings.setValue("edit_tint", self.tint_edit.text())
        self.settings.setValue("edit_border_width", self.border_width_spin.value())
        self.settings.setValue("edit_border_color", self.border_color_edit.text())
        self.settings.setValue("filters_expanded", self.filter_toggle.isChecked())
        self.settings.setValue("adv_expanded", self.adv_toggle.isChecked())
        self.settings.setValue("edits_expanded", self.edit_toggle.isChecked())
        self.settings.setValue("active_page", getattr(self, "_active_workspace_page", "convert"))
        self.settings.setValue("geometry", self.saveGeometry())
        # Format filter states
        filter_state = {name: chk.isChecked() for name, chk in self._format_filters.items()}
        self.settings.setValue("format_filters", json.dumps(filter_state))

    def _maybe_migrate_settings(self):
        """Bump on-disk QSettings shape to current SETTINGS_SCHEMA."""
        try:
            stored = int(self.settings.value("settings_version", 0))
        except (TypeError, ValueError):
            stored = 0
        if stored > SETTINGS_SCHEMA:
            self._settings_schema_supported = False
            _diag_log(
                f"QSettings schema v{stored} is newer than supported v{SETTINGS_SCHEMA}; using defaults",
                level="WARNING",
            )
            return False
        if stored == SETTINGS_SCHEMA:
            self._settings_schema_supported = True
            return True

        # Migration v0/v1 -> v2: format index 6 used to be disabled in some
        # builds when pillow-jxl wasn't present; coerce out-of-range stored
        # values to 0 (auto) so _restore_state doesn't blow up.
        if stored < 2:
            try:
                fmt_v = self.settings.value("fmt")
                if fmt_v is not None:
                    idx = int(fmt_v)
                    if not (0 <= idx <= 6):
                        self.settings.setValue("fmt", 0)
            except (TypeError, ValueError):
                self.settings.setValue("fmt", 0)

        self.settings.setValue("settings_version", SETTINGS_SCHEMA)
        self._settings_schema_supported = True
        _diag_log(f"QSettings migrated from v{stored} to v{SETTINGS_SCHEMA}")
        return True

    @staticmethod
    def _safe_int(v, default=0):
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def _restore_state(self):
        if not self._maybe_migrate_settings():
            return
        if v := self.settings.value("src"):
            self.src_edit.setText(v)
        if v := self.settings.value("dst"):
            self.dst_edit.setText(v)
        idx = self._safe_int(self.settings.value("fmt"))
        if idx is not None and 0 <= idx < self.fmt_combo.count():
            self.fmt_combo.setCurrentIndex(idx)
        if (n := self._safe_int(self.settings.value("quality"))) is not None:
            self.quality_slider.setValue(n)
        if (n := self._safe_int(self.settings.value("workers"))) is not None:
            self.workers_spin.setValue(n)
        if (v := self.settings.value("recursive")) is not None:
            self.recursive_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("structure")) is not None:
            self.structure_chk.setChecked(v == "true" or v is True)
        if (n := self._safe_int(self.settings.value("metadata_mode"))) is not None:
            if 0 <= n < self.meta_combo.count():
                self.meta_combo.setCurrentIndex(n)
        elif (v := self.settings.value("metadata")) is not None:
            if v == "true" or v is True:
                self.meta_combo.setCurrentIndex(0)
            else:
                self.meta_combo.setCurrentIndex(3)
        if (v := self.settings.value("skip_existing")) is not None:
            self.skip_existing_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("progressive_jpeg")) is not None:
            self.progressive_jpeg_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("jpegli")) is not None:
            self.jpegli_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("lossless_webp")) is not None:
            self.lossless_webp_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("resize_enabled")) is not None:
            self.resize_chk.setChecked(v == "true" or v is True)
        n = self._safe_int(self.settings.value("resize_mode"))
        if n is not None and 0 <= n < self.resize_combo.count():
            self.resize_combo.blockSignals(True)
            self.resize_combo.setCurrentIndex(n)
            self.resize_combo.blockSignals(False)
            if n == 0:
                self.resize_spin.setRange(100, 10000)
                self.resize_spin.setSuffix(" px")
            else:
                self.resize_spin.setRange(1, 500)
                self.resize_spin.setSuffix(" %")
        if (n := self._safe_int(self.settings.value("resize_value"))) is not None:
            self.resize_spin.setValue(n)
        if (v := self.settings.value("prefix")) is not None:
            self.prefix_edit.setText(v)
        if (v := self.settings.value("suffix")) is not None:
            self.suffix_edit.setText(v)
        if (v := self.settings.value("chroma_subsampling")) is not None:
            self.chroma_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("convert_to_srgb")) is not None:
            self.srgb_chk.setChecked(v == "true" or v is True)
        if (n := self._safe_int(self.settings.value("tiff_compression"))) is not None and 0 <= n < self.tiff_comp_combo.count():
            self.tiff_comp_combo.setCurrentIndex(n)
        if (n := self._safe_int(self.settings.value("png_compress_level"))) is not None:
            self.png_level_spin.setValue(n)
        if (v := self.settings.value("strip_metadata")) is not None:
            if (v == "true" or v is True) and self._safe_int(self.settings.value("metadata_mode")) is None:
                self.meta_combo.setCurrentIndex(3)
        if (v := self.settings.value("auto_open_output")) is not None:
            self.auto_open_chk.setChecked(v == "true" or v is True)
        stored_when_done = self._safe_int(self.settings.value("when_done"))
        if stored_when_done not in (None, 0):
            self.settings.setValue("when_done", 0)
        self.when_done_combo.setCurrentIndex(0)
        if v := self.settings.value("template"):
            self.template_edit.setText(v)
        if (n := self._safe_int(self.settings.value("dpi"))) is not None:
            self.dpi_spin.setValue(n)
        if (n := self._safe_int(self.settings.value("avif_speed"))) is not None:
            self.avif_speed_spin.setValue(n)
        if (n := self._safe_int(self.settings.value("avif_codec"))) is not None and 0 <= n < self.avif_codec_combo.count():
            if n and AVIF_CODEC_CHOICES[n] not in _avif_encoders():
                self._log(f"AVIF codec {AVIF_CODEC_CHOICES[n]} isn't in this Pillow build, so Auto is used.")
                n = 0
            self.avif_codec_combo.setCurrentIndex(n)
        if (n := self._safe_int(self.settings.value("frames_mode"))) is not None and 0 <= n < self.frames_combo.count():
            self.frames_combo.setCurrentIndex(n)
        if (n := self._safe_int(self.settings.value("tone_map"))) is not None and 0 <= n < self.tone_map_combo.count():
            self.tone_map_combo.setCurrentIndex(n)
        if v := self.settings.value("icc_override"):
            self.icc_edit.setText(v)
        if v := self.settings.value("watermark"):
            self.watermark_edit.setText(v)
        if v := self.settings.value("canvas"):
            self.canvas_edit.setText(v)
        if v := self.settings.value("canvas_bg"):
            self.canvas_bg_edit.setText(v)
        if v := self.settings.value("background"):
            self.background_edit.setText(v)
        if v := self.settings.value("exclude"):
            self.exclude_edit.setText(v)
        if v := self.settings.value("max_file_size"):
            self.max_file_size_edit.setText(v)
        if (n := self._safe_int(self.settings.value("max_pixels"))) is not None:
            self.max_pixels_spin.setValue(n)
        if v := self.settings.value("max_decoded_bytes"):
            self.max_decoded_bytes_edit.setText(v)
        if (n := self._safe_int(self.settings.value("max_frames"))) is not None:
            self.max_frames_spin.setValue(n)
        try:
            stored_decode_seconds = float(self.settings.value("max_decode_seconds"))
        except (TypeError, ValueError):
            stored_decode_seconds = None
        if stored_decode_seconds is not None and math.isfinite(stored_decode_seconds):
            self.max_decode_seconds_spin.setValue(max(0.0, stored_decode_seconds))
        if (v := self.settings.value("xmp_sidecar")) is not None:
            self.xmp_sidecar_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("keep_dates")) is not None:
            self.keep_dates_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("recompress")) is not None:
            self.recompress_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("only_if_smaller_enabled")) is not None:
            self.only_if_smaller_chk.setChecked(v == "true" or v is True)
        if (n := self._safe_int(self.settings.value("only_if_smaller_pct"))) is not None:
            self.only_if_smaller_spin.setValue(n)
        if (n := self._safe_int(self.settings.value("target_kb"))) is not None:
            self.target_kb_spin.setValue(n)
        for key, spin in (("target_psnr", self.target_psnr_spin), ("target_ssimulacra2", self.target_ssim2_spin)):
            try:
                spin.setValue(float(self.settings.value(key) or 0))
            except (TypeError, ValueError):
                pass
        if (v := self.settings.value("verify_quality")) is not None:
            self.verify_quality_chk.setChecked(v == "true" or v is True)
        if (v := self.settings.value("png_lossy")) is not None:
            self.png_lossy_chk.setChecked(v == "true" or v is True)
        for key, widget in (
            ("edit_brightness", self.brightness_spin),
            ("edit_contrast", self.contrast_spin),
            ("edit_saturation", self.saturation_spin),
            ("edit_sharpness", self.sharpness_spin),
            ("edit_hue", self.hue_spin),
            ("edit_vignette", self.vignette_spin),
            ("edit_grain", self.grain_spin),
            ("edit_border_width", self.border_width_spin),
        ):
            if (n := self._safe_int(self.settings.value(key))) is not None:
                widget.setValue(n)
        if (v := self.settings.value("edit_blur")) is not None:
            try:
                self.blur_spin.setValue(float(v))
            except (TypeError, ValueError):
                pass
        for key, widget in (
            ("edit_grayscale", self.grayscale_chk),
            ("edit_sepia", self.sepia_chk),
            ("edit_invert", self.invert_chk),
        ):
            if (v := self.settings.value(key)) is not None:
                widget.setChecked(v == "true" or v is True)
        for key, widget in (
            ("edit_tint", self.tint_edit),
            ("edit_border_color", self.border_color_edit),
        ):
            if (v := self.settings.value(key)) is not None:
                widget.setText(str(v))
        for key, widget in (
            ("edit_preset", self.edit_preset_combo),
            ("social_canvas", self.social_combo),
        ):
            if (v := self.settings.value(key)) is not None:
                index = widget.findData(str(v))
                if index >= 0:
                    widget.setCurrentIndex(index)
        if (v := self.settings.value("filters_expanded")) is not None:
            expanded = v == "true" or v is True
            self.filter_toggle.setChecked(expanded)
            self._toggle_filters(expanded)
        if (v := self.settings.value("adv_expanded")) is not None:
            expanded = v == "true" or v is True
            self.adv_toggle.setChecked(expanded)
            self._toggle_advanced(expanded)
        if (v := self.settings.value("edits_expanded")) is not None:
            expanded = v == "true" or v is True
            self.edit_toggle.setChecked(expanded)
            self._toggle_batch_edits(expanded)
        if v := self.settings.value("geometry"):
            self.restoreGeometry(v)
        # Restore format filter states
        if v := self.settings.value("format_filters"):
            try:
                saved = json.loads(v)
                for name, checked in saved.items():
                    if name in self._format_filters and self._format_filters[name].isEnabled():
                        self._format_filters[name].setChecked(checked)
            except (json.JSONDecodeError, TypeError):
                pass
        active_page = str(self.settings.value("active_page", "convert") or "convert")
        self._select_workspace_page(
            active_page if active_page in self._page_widgets else "convert"
        )

    def closeEvent(self, event):
        self._closing = True
        self._save_state()
        plugin_worker = getattr(self, "_plugin_page_worker", None)
        if plugin_worker is not None and plugin_worker.isRunning():
            plugin_worker.requestInterruption()
            if not plugin_worker.wait(5000):
                self.status_bar.showMessage(self.tr("Waiting for plugin inventory to stop..."))
                event.ignore()
                return
        if self._update_worker:
            try:
                self._update_worker.result.disconnect(self._on_update_result)
            except (TypeError, RuntimeError):
                pass
            if self._update_worker.isRunning():
                self._update_worker.requestInterruption()
                if not self._update_worker.wait(5000):
                    self.status_bar.showMessage(self.tr("Waiting for update check to stop..."))
                    event.ignore()
                    return
        self._stop_thumbnails()
        for loader in self._old_loaders:
            loader.wait(10000)
        if self._compare_dialog is not None:
            self._compare_dialog.close()
        for profile_run in self.findChildren(_RunNowWorker):
            profile_run.stop()
            if not profile_run.wait(10000):
                self._deferred_close = True
                profile_run.finished.connect(self._on_conversion_thread_finished)
                self.hide()
                event.ignore()
                return
        if self._dedup_worker and self._dedup_worker.isRunning():
            self.status_bar.showMessage(self.tr("Waiting for similar-image scan to stop..."))
            self._dedup_worker.stop()
            if not self._dedup_worker.wait(10000):
                self.status_bar.showMessage(self.tr("Similar-image scan is still stopping; close again when it finishes."))
                event.ignore()
                return
        if hasattr(self, "_scanner") and self._scanner.isRunning():
            self.status_bar.showMessage(self.tr("Waiting for scan to stop..."))
            self._scanner.stop()
            if not self._scanner.wait(10000):
                self.status_bar.showMessage(self.tr("Scan is still stopping; close again when it finishes."))
                event.ignore()
                return
        if self._undo_worker and self._undo_worker.isRunning():
            self._deferred_close = True
            self.hide()
            event.ignore()
            return
        if self._worker and self._worker.isRunning():
            self.status_bar.showMessage(self.tr("Waiting for conversion to finish..."))
            self._worker.stop()
            if not self._worker.wait(10000):
                self._deferred_close = True
                self._set_workflow_state(
                    self.tr("Finishing"),
                    self.tr("The active conversion is finishing safely; the window will close when it is done."),
                    "warning",
                )
                self.hide()
                event.ignore()
                return
        self._tray.hide()
        super().closeEvent(event)


# ── CLI Mode ──────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    """Build argument parser for CLI mode."""
    p = _CliParser(
        prog="imgconverter",
        description=f"ImgConverter v{APP_VERSION} - High-performance image batch converter",
    )
    p.add_argument("--version", action="version", version=f"ImgConverter v{APP_VERSION}")
    p.add_argument("--locale", type=str, default=None, metavar="LOCALE",
                   help="GUI language override (system, en, or es); restart after changing the saved choice")
    p.add_argument("--install-deps", action="store_true",
                   help="Install/upgrade required + optional Python dependencies, then exit")
    p.add_argument("-i", "--input", type=str, help="Source file or directory to scan")
    p.add_argument("--files", nargs="+", metavar="PATH",
                   help="One or more selected image files/directories to convert (used by shell integration)")
    p.add_argument("paths", nargs="*", metavar="FILE",
                   help="Open these images, or a folder, in the window (what Open with and dropping "
                        "files on the app icon do)")
    p.add_argument("-o", "--output", type=str, help="Output directory (default: <input>/converted)")
    p.add_argument("-f", "--format", type=str, default="auto",
                   help="Output format (default: auto)")
    p.add_argument("-q", "--quality", type=int, default=92, help="JPEG/WebP quality 50-100 (default: 92); for HTJ2K, 100 is lossless")
    p.add_argument("-w", "--workers", type=int, default=min(os.cpu_count() or 4, 8),
                   help="Parallel worker count (default: min(cpu_count, 8))")
    p.add_argument("--in-place", action="store_true", help=f"Convert next to originals and move each original to the {TRASH_NAME}")
    p.add_argument("--recursive", action="store_true", default=True, dest="recursive",
                   help="Scan subdirectories (default)")
    p.add_argument("--no-recursive", action="store_false", dest="recursive",
                   help="Only scan top-level directory")
    p.add_argument("--dry-run", action="store_true", help="List files that would be converted, then exit")
    p.add_argument("--proof", type=int, default=None, metavar="N",
                   help="Convert N representative files to a temp folder, report size deltas, then exit. "
                        "Proof outputs are kept in a temp folder for inspection — delete manually.")
    p.add_argument("--strip-metadata", action="store_true", help="Remove all metadata from output files")
    p.add_argument("--strip-gps", action="store_true",
                   help="Strip GPS/location data while preserving copyright and color profiles")
    p.add_argument("--strip-device", action="store_true",
                   help="Strip camera make/model/serial numbers (combine with --strip-gps for full privacy)")
    p.add_argument("--resize", type=str, default=None, metavar="MODE:VALUE",
                   help="Resize images, e.g. max_dim:1920 or scale:50")
    p.add_argument("--skip-existing", action="store_true",
                   help="Skip files where output already exists")
    p.add_argument("--progressive", action="store_true",
                   help="Save JPEGs as progressive")
    p.add_argument("--jpegli", action="store_true",
                   help="Write JPEGs with Jpegli (needs imagecodecs): about 11-15%% smaller "
                        "at the same look with --chroma-420, a few %% at 4:4:4")
    p.add_argument("--chroma-420", action="store_true",
                   help="Use 4:2:0 chroma subsampling for JPEG")
    p.add_argument("--lossless", action="store_true",
                   help="Save WebP in lossless mode")
    p.add_argument("--srgb", action="store_true",
                   help="Convert embedded ICC profiles to sRGB")
    p.add_argument("--prefix", type=str, default="",
                   help="Prepend text to output filenames")
    p.add_argument("--suffix", type=str, default="",
                   help="Append text to output filenames")
    p.add_argument("--tiff-compression", type=str, default="none",
                   choices=["none", "lzw", "deflate"],
                   help="TIFF compression method (default: none)")
    p.add_argument("--png-level", type=int, default=6,
                   help="PNG compression level 1-9 (default: 6)")
    p.add_argument("--png-lossy", action="store_true",
                   help="Run pngquant on PNG output for 50-80%% size reduction via "
                        "lossy quantization + dithering. Requires pngquant on PATH.")
    p.add_argument("--no-structure", action="store_true",
                   help="Flatten output (no subdirectory mirroring)")
    p.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                   help="Glob pattern to exclude (repeatable). Example: --exclude '*.thumb.*' --exclude 'cache/**'")
    p.add_argument("--stdin-files", action="store_true",
                   help="Read file paths from stdin (one per line). Mutually exclusive with --input and --files. "
                        "Use --stdin-null for NUL-delimited input (find -print0 compatible).")
    p.add_argument("--stdin-null", action="store_true",
                   help="With --stdin-files, use NUL byte as delimiter instead of newline (for find -print0)")
    p.add_argument("--no-keep-dates", action="store_true",
                   help="Give converted files today's date instead of the original's modified "
                        "(and on Windows, created) date")
    p.add_argument("--no-exiftool", action="store_true",
                   help="Skip ExifTool tag-copy pass even when exiftool is on PATH (uses Pillow EXIF/ICC/XMP only)")
    p.add_argument("--template", type=str, default=None, metavar="STR",
                   help="Output filename template. Tokens: {stem} {ext} {fmt} "
                        "{src_dir} {rel_dir} {width} {height} {date[:FMT]} "
                        "{seq[:###]}. Example: --template '{rel_dir}/{stem}_{width}x{height}'. "
                        "Overrides --prefix/--suffix.")
    p.add_argument("--report", type=str, default=None, metavar="PATH",
                   help="Write structured per-file JSON report to PATH after conversion. "
                        "Top-level object includes schema_version, summary, performance, and files; "
                        "paths are redacted.")
    p.add_argument("--support-bundle", type=str, default=None, metavar="PATH",
                   help="Write a redacted diagnostic zip with app, platform, dependency, "
                        "optional-tool, plugin trust, settings schema, recent log and crash log data, then exit")
    p.add_argument("--history", action="store_true",
                   help="Print redacted local batch-session history as JSON, then exit")
    p.add_argument("--preset", type=str, default=None, metavar="NAME",
                   help="Load a preset. Flags you type win over the preset's values")
    p.add_argument("--list-presets", action="store_true",
                   help="List available presets (built-ins + ~/.imgconverter/presets/*.json) and exit")
    p.add_argument("--export-preset", nargs=2, default=None, metavar=("NAME", "PATH"),
                   help="Export a preset as a shareable JSON bundle, then exit")
    p.add_argument("--import-preset", type=str, default=None, metavar="PATH",
                   help="Import a preset bundle JSON file into ~/.imgconverter/presets/, then exit")
    p.add_argument("--list-plugins", action="store_true",
                   help="List plugin files with trust status without loading them, then exit")
    p.add_argument("--trust-plugin", type=str, default=None, metavar="PATH",
                   help="Trust a plugin file in ~/.imgconverter/plugins/ by recording its SHA-256, then exit")
    p.add_argument("--untrust-plugin", type=str, default=None, metavar="NAME",
                   help="Remove a plugin from the local trust manifest, then exit")
    p.add_argument("--only-if-smaller", type=float, default=None, metavar="PCT",
                   help="Discard output and keep original when output is not at least PCT%% smaller "
                        "than source (e.g. --only-if-smaller 20 means keep only when output <= 80%% of input)")
    p.add_argument("--dpi", type=int, default=None, metavar="DPI",
                   help="Set output DPI tag for JPEG / PNG / TIFF (e.g. --dpi 300 for print)")
    p.add_argument("--icc", type=str, default=None, metavar="PROFILE",
                   help="Embed ICC profile in output. Built-in: 'sRGB'. Or path to .icc/.icm file. "
                        "Mutually exclusive with --srgb (--srgb wins).")
    p.add_argument("--xmp-sidecar", action="store_true",
                   help="Emit a .xmp sidecar alongside output (Adobe Bridge / darktable convention)")
    p.add_argument("--recompress", action="store_true",
                   help="For JPEG->JPEG: run jpegoptim / jpegtran for pixel-lossless size reduction "
                        "instead of decode-re-encode. Requires jpegoptim or jpegtran on PATH.")
    p.add_argument("--target-kb", type=float, default=None, metavar="N",
                   help="Binary-search quality to hit a target output size (kilobytes). "
                        "Up to 8 iterations; result.warnings logs the picked quality.")
    p.add_argument("--target-psnr", type=float, default=None, metavar="DB",
                   help="Binary-search quality to hit a minimum PSNR (dB) vs source. "
                        "40+ dB is excellent; 30 dB is visibly degraded.")
    p.add_argument("--target-ssimulacra2", type=float, default=None, metavar="SCORE",
                   help="Binary-search quality to hit a minimum SSIMULACRA2 score vs source. "
                        "70+ is excellent; 50 is noticeable; <30 is poor. Requires ssimulacra2 package.")
    p.add_argument("--watermark", type=str, default=None, metavar="SPEC",
                   help="Watermark text or path to PNG. Spec: 'TEXT|position|opacity' "
                        "(positions: top-left top top-right left center right "
                        "bottom-left bottom bottom-right; opacity 0.0-1.0). "
                        "Example: --watermark '\u00a9 2026|bottom-right|0.7' or "
                        "--watermark 'logo.png|top-left|0.4'")
    p.add_argument("--canvas", type=str, default=None, metavar="WxH",
                   help="Pad output to a canvas of WxH pixels with background fill, "
                        "preserving aspect ratio. Example: --canvas 1920x1080")
    p.add_argument("--canvas-bg", type=str, default="transparent", metavar="COLOR",
                   help="Canvas background: 'transparent' (default), '#RRGGBB', "
                        "'#RRGGBBAA', or named color")
    p.add_argument("--background", type=str, default="white", metavar="COLOR",
                   help="Color behind see-through areas in JPEG files, which can't store "
                        "transparency: '#RRGGBB' or named color (default: white)")
    # ── Editing layer (folded in from ImageForge) ──────────────────────────
    edit = p.add_argument_group("editing (batch adjustments & effects)")
    edit.add_argument("--brightness", type=int, default=None, metavar="N",
                      help="Brightness adjustment -100..100 (0 = none)")
    edit.add_argument("--contrast", type=int, default=None, metavar="N",
                      help="Contrast adjustment -100..100 (0 = none)")
    edit.add_argument("--saturation", type=int, default=None, metavar="N",
                      help="Saturation adjustment -100..100 (0 = none)")
    edit.add_argument("--sharpness", type=int, default=None, metavar="N",
                      help="Sharpen 0..100 via unsharp mask (0 = none)")
    edit.add_argument("--blur", type=float, default=None, metavar="PX",
                      help="Gaussian blur radius 0..20 px (0 = none)")
    edit.add_argument("--hue", type=int, default=None, metavar="DEG",
                      help="Hue rotation 0..360 degrees")
    edit.add_argument("--grayscale", action="store_true",
                      help="Convert output to grayscale")
    edit.add_argument("--sepia", action="store_true",
                      help="Apply a sepia tone")
    edit.add_argument("--invert", action="store_true",
                      help="Invert colours (negative)")
    edit.add_argument("--vignette", type=int, default=None, metavar="N",
                      help="Radial edge darkening 0..100 (0 = none)")
    edit.add_argument("--grain", type=int, default=None, metavar="N",
                      help="Film-grain noise overlay 0..100 (0 = none)")
    edit.add_argument("--tint", type=str, default=None, metavar="COLOR@N",
                      help="Colour tint, e.g. '#3a6ea5@20' or 'teal@30' "
                           "(strength 0..100). Multiply-blend colour cast.")
    edit.add_argument("--border", type=int, default=None, metavar="PX",
                      help="Solid border width in px (0 = none)")
    edit.add_argument("--border-color", type=str, default="#ffffff", metavar="COLOR",
                      help="Border colour: '#RRGGBB' or named (default #ffffff)")
    edit.add_argument("--adjust-preset", type=str, default=None,
                      choices=sorted(ADJUST_PRESETS),
                      help="Named look applied before explicit flags "
                           "(vivid, muted, bw, vintage, cold, warm). "
                           "Numeric flags stack on top; toggles OR together.")
    edit.add_argument("--social", type=str, default=None,
                      choices=sorted(SOCIAL_PRESETS),
                      help="Pad output to a social-media canvas size, e.g. "
                           "instagram-post, youtube-thumbnail, og-image. "
                           "Overridden by an explicit --canvas.")
    p.add_argument("--avif-speed", type=int, default=6, metavar="N",
                   help="AVIF encoding speed 0-10 (default: 6). Lower = smaller file, "
                        "slower encode. 0 = best compression, 10 = fastest.")
    p.add_argument("--avif-codec", type=str, default="auto",
                   choices=["auto", "aom", "rav1e", "svt"],
                   help="AVIF encoder. 'auto' (default) lets Pillow choose. Pillow's own "
                        "wheels carry only aom, which made the smallest files in a 24-photo "
                        "test; rav1e and svt need a Pillow built with them.")
    p.add_argument("--max-file-size", type=str, default=None, metavar="SIZE",
                   help="Skip files larger than SIZE. Accepts: '500MB', '2GB', '100KB'. "
                        "Prevents OOM on multi-gigapixel images.")
    p.add_argument("--max-pixels", type=int, default=DEFAULT_MAX_PIXELS, metavar="N",
                   help=f"Reject decoded images above N pixels (default: {DEFAULT_MAX_PIXELS:,}).")
    p.add_argument("--max-decoded-bytes", type=str, default="512MB", metavar="SIZE",
                   help="Reject decoded pixels above SIZE (default: 512MB; accepts B, KB, MB, GB, TB).")
    p.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, metavar="N",
                   help=f"Reject animated/multi-page inputs above N frames (default: {DEFAULT_MAX_FRAMES}).")
    p.add_argument("--max-decode-seconds", type=float, default=DEFAULT_MAX_DECODE_SECONDS, metavar="SEC",
                   help="Reject a source when decoding exceeds SEC seconds (0 disables; default: disabled).")
    p.add_argument("--render-dpi", type=float, default=0.0, metavar="DPI",
                   help=f"Draw SVG and PDF sources at DPI (default: an SVG's own size, {PDF_DPI} for PDF pages)")
    p.add_argument("--register-shell", action="store_true",
                   help="Install OS shell integration: Windows Explorer right-click menu "
                        "or Linux .desktop file. macOS prints Automator recipe. Then exit.")
    p.add_argument("--show-errors", action="store_true",
                   help="Show errors in a message box too. The file manager menu uses this, "
                        "because it has no console")
    p.add_argument("--unregister-shell", action="store_true",
                   help="Remove the shell integration installed by --register-shell")
    p.add_argument("--use-cache", action="store_true",
                   help="Skip files that were already converted with the same settings, as long as the "
                        "output still exists with the same size")
    p.add_argument("--clear-cache", action="store_true",
                   help="Delete ~/.cache/imgconverter/seen.sqlite and exit")
    p.add_argument("--resume", action="store_true",
                   help="Resume a previously interrupted batch from the durable per-file journal "
                        "(legacy queue fallback supported)")
    p.add_argument("--frames", type=str, default="first", choices=["first", "all", "animate"],
                   help="Multi-frame source handling: 'first' (default - first frame only), "
                        "'all' (export every frame as {stem}.NNN.{ext}), "
                        "'animate' (preserve as animated WebP/PNG/GIF; falls back to 'all' if "
                        "target format can't carry animation)")
    p.add_argument("--watch", action="store_true",
                   help="Watch --input directory and convert existing and new files as they arrive. "
                        "Polling-based; --watch-interval controls cadence. Ctrl-C to stop.")
    p.add_argument("--watch-interval", type=float, default=2.0, metavar="SEC",
                   help="Watch-mode poll interval in seconds (default 2.0)")
    p.add_argument("--tone-map", type=str, default="none",
                   choices=["none", "reinhard", "hable", "clip"],
                   help="Turn HDR (PQ or HLG) pictures into normal ones. Other pictures "
                        "aren't touched. 'none' (default), 'reinhard' (gentle), "
                        "'hable' (Uncharted 2 filmic), 'clip' (hard clamp).")
    p.add_argument("--cpu-priority", choices=["normal", "low"], default="normal",
                   help="Process priority for conversion workers. 'low' sets BELOW_NORMAL (Windows) "
                        "or nice(10) (Unix), keeping the system responsive during large batches.")
    p.add_argument("--use-processes", action="store_true",
                   help="Use a ProcessPoolExecutor instead of ThreadPoolExecutor. "
                        "Bypasses the GIL on Python interpreters that still have it; "
                        "no benefit on free-threaded builds. Cost: per-image fork overhead.")
    p.add_argument("--sidecar-history", action="store_true",
                   help="Write {output}.imgconverter.json next to each converted file with the "
                        "exact preset that produced it. Enables reproducible re-runs.")
    p.add_argument("--backend", type=str, default="pillow",
                   choices=["pillow", "vips"],
                   help="Encoder/decoder backend. 'pillow' (default) or 'vips' (requires "
                        "pyvips; tile-streams for huge images).")
    p.add_argument("--backend-info", action="store_true",
                   help="Print backend capability JSON for Pillow and vips, then exit")
    p.add_argument("--backend-benchmark", type=str, default=None, metavar="PATH",
                   help="With --backend-info, benchmark each available backend against one image")
    p.add_argument("--format-matrix", action="store_true",
                   help="Print input/output format capability matrix as JSON, then exit")
    p.add_argument("--verify-quality", action="store_true",
                   help="After each conversion, run butteraugli (preferred) or "
                        "ffmpeg-quality-metrics if available, logging PSNR/SSIM "
                        "or butteraugli score in result.warnings.")
    p.add_argument("--progress", action="store_true",
                   help="Emit JSON Lines per-file events to stderr for machine consumption. "
                        "Events: scan_start, scan_done, file_start, file_done, batch_done.")
    p.add_argument("--when-done", type=str, default="nothing",
                   choices=["nothing", "close", "sleep", "shutdown"],
                   help="Action after batch completion: nothing (default), close (exit app), "
                        "sleep (system sleep), shutdown (system shutdown).")
    p.add_argument("--max-memory", type=int, default=None, metavar="PCT",
                   help="Warn when free system memory drops below PCT%% (default: disabled). "
                        "Requires psutil or falls back to platform checks.")
    p.add_argument("--dedup-warn", action="store_true",
                   help="After scan, log near-duplicate image pairs using perceptual hashing. "
                        "Requires imagehash (pip install imagehash). Does not block conversion.")
    p.add_argument("--dedup-skip", action="store_true",
                   help="Skip near-duplicates: keep only the largest file in each duplicate group. "
                        "Requires imagehash (pip install imagehash).")
    return p


CLI_FLAG_PARITY = {
    "--version": {"surface": "cli-only", "gui": (), "readme": True, "note": "Version command"},
    "--locale": {"surface": "internal-only", "gui": (), "readme": True, "note": "GUI language override"},
    "--install-deps": {"surface": "admin-only", "gui": (), "readme": True, "note": "Dependency installer"},
    "--input": {"surface": "gui", "gui": ("src_edit", "src_btn"), "readme": True, "note": "Source picker"},
    "--files": {"surface": "cli-only", "gui": (), "readme": True, "note": "Shell integration and direct file selection"},
    "--render-dpi": {"surface": "cli-only", "gui": (), "readme": True,
                     "note": "SVG and PDF render resolution; the window uses the defaults"},
    "--output": {"surface": "gui", "gui": ("dst_edit", "dst_btn"), "readme": True, "note": "Output picker"},
    "--format": {"surface": "gui", "gui": ("fmt_combo",), "readme": True, "note": "Output format selector"},
    "--quality": {"surface": "gui", "gui": ("quality_slider",), "readme": True, "note": "Quality slider"},
    "--workers": {"surface": "gui", "gui": ("workers_spin",), "readme": True, "note": "Worker count"},
    "--in-place": {"surface": "gui", "gui": ("inplace_chk",), "readme": True, "note": "Verified in-place conversion"},
    "--recursive": {"surface": "gui", "gui": ("recursive_chk",), "readme": True, "note": "Recursive scan toggle"},
    "--no-recursive": {"surface": "gui", "gui": ("recursive_chk",), "readme": True, "note": "Recursive scan toggle inverse"},
    "--dry-run": {"surface": "gui", "gui": ("scan_btn", "_review_table"), "readme": True, "note": "Scan lists what a batch would convert and writes nothing"},
    "--proof": {"surface": "cli-only", "gui": (), "readme": True, "note": "Sample proof run"},
    "--strip-metadata": {"surface": "gui", "gui": ("meta_combo",), "readme": True, "note": "Metadata removal (meta_combo index 3)"},
    "--strip-gps": {"surface": "gui", "gui": ("meta_combo",), "readme": True, "note": "GPS/location privacy strip"},
    "--strip-device": {"surface": "gui", "gui": ("meta_combo",), "readme": True, "note": "Camera make/model/serial privacy strip"},
    "--resize": {"surface": "gui", "gui": ("resize_chk", "resize_combo", "resize_spin"), "readme": True, "note": "Resize controls"},
    "--skip-existing": {"surface": "gui", "gui": ("skip_existing_chk",), "readme": True, "note": "Resume by output existence"},
    "--progressive": {"surface": "gui", "gui": ("progressive_jpeg_chk",), "readme": True, "note": "Progressive JPEG toggle"},
    "--jpegli": {"surface": "gui", "gui": ("jpegli_chk",), "readme": True, "note": "Jpegli JPEG encoder toggle"},
    "--chroma-420": {"surface": "gui", "gui": ("chroma_chk",), "readme": True, "note": "JPEG chroma toggle"},
    "--lossless": {"surface": "gui", "gui": ("lossless_webp_chk",), "readme": True, "note": "Lossless WebP toggle"},
    "--srgb": {"surface": "gui", "gui": ("srgb_chk",), "readme": True, "note": "sRGB conversion"},
    "--prefix": {"surface": "gui", "gui": ("prefix_edit",), "readme": True, "note": "Filename prefix"},
    "--suffix": {"surface": "gui", "gui": ("suffix_edit",), "readme": True, "note": "Filename suffix"},
    "--tiff-compression": {"surface": "gui", "gui": ("tiff_comp_combo",), "readme": True, "note": "TIFF compression"},
    "--png-level": {"surface": "gui", "gui": ("png_level_spin",), "readme": True, "note": "PNG compression"},
    "--png-lossy": {"surface": "gui", "gui": ("png_lossy_chk",), "readme": True, "note": "pngquant toggle"},
    "--no-structure": {"surface": "gui", "gui": ("structure_chk",), "readme": True, "note": "Folder structure inverse"},
    "--exclude": {"surface": "gui", "gui": ("exclude_edit",), "readme": True, "note": "Glob exclusion"},
    "--stdin-files": {"surface": "cli-only", "gui": (), "readme": True, "note": "Read file paths from stdin"},
    "--stdin-null": {"surface": "cli-only", "gui": (), "readme": True, "note": "NUL-delimited stdin paths"},
    "--no-exiftool": {"surface": "cli-only", "gui": (), "readme": True, "note": "CLI metadata backend override"},
    "--no-keep-dates": {"surface": "gui", "gui": ("keep_dates_chk",), "readme": True, "note": "Original file dates (inverse)"},
    "--template": {"surface": "gui", "gui": ("template_edit",), "readme": True, "note": "Filename template"},
    "--report": {"surface": "gui", "gui": ("export_csv_btn",), "readme": True, "note": "JSON report; the window exports JSON or CSV"},
    "--support-bundle": {"surface": "admin-only", "gui": ("export_support_btn",), "readme": True, "note": "Redacted diagnostics export"},
    "--history": {"surface": "gui", "gui": ("history_btn",), "readme": True, "note": "Redacted local batch history"},
    "--preset": {"surface": "gui", "gui": ("_preset_btn",), "readme": True, "note": "Preset loader"},
    "--list-presets": {"surface": "cli-only", "gui": ("_preset_btn",), "readme": True, "note": "CLI preset inventory; GUI preset menu"},
    "--export-preset": {"surface": "cli-only", "gui": (), "readme": True, "note": "Export preset as shareable bundle"},
    "--import-preset": {"surface": "cli-only", "gui": (), "readme": True, "note": "Import preset bundle"},
    "--list-plugins": {"surface": "admin-only", "gui": (), "readme": True, "note": "Trust-safe plugin inventory"},
    "--trust-plugin": {"surface": "admin-only", "gui": (), "readme": True, "note": "Plugin trust manifest write"},
    "--untrust-plugin": {"surface": "admin-only", "gui": (), "readme": True, "note": "Plugin trust manifest removal"},
    "--only-if-smaller": {"surface": "gui", "gui": ("only_if_smaller_chk", "only_if_smaller_spin"), "readme": True, "note": "Keep smaller outputs only"},
    "--dpi": {"surface": "gui", "gui": ("dpi_spin",), "readme": True, "note": "DPI override"},
    "--icc": {"surface": "gui", "gui": ("icc_edit",), "readme": True, "note": "ICC override"},
    "--xmp-sidecar": {"surface": "gui", "gui": ("xmp_sidecar_chk",), "readme": True, "note": "XMP sidecar"},
    "--recompress": {"surface": "gui", "gui": ("recompress_chk",), "readme": True, "note": "Lossless JPEG recompress"},
    "--target-kb": {"surface": "gui", "gui": ("target_kb_spin",), "readme": True, "note": "Target file size"},
    "--target-psnr": {"surface": "gui", "gui": ("target_psnr_spin",), "readme": True, "note": "Quality metric automation"},
    "--target-ssimulacra2": {"surface": "gui", "gui": ("target_ssim2_spin",), "readme": True, "note": "Perceptual quality targeting"},
    "--watermark": {"surface": "gui", "gui": ("watermark_edit",), "readme": True, "note": "Watermark spec"},
    "--canvas": {"surface": "gui", "gui": ("canvas_edit",), "readme": True, "note": "Canvas size"},
    "--canvas-bg": {"surface": "gui", "gui": ("canvas_bg_edit",), "readme": True, "note": "Canvas fill"},
    "--background": {"surface": "gui", "gui": ("background_edit", "background_btn"), "readme": True, "note": "Color behind transparency in JPEG"},
    "--brightness": {"surface": "gui", "gui": ("brightness_spin",), "readme": True, "note": "Editing: brightness adjustment"},
    "--contrast": {"surface": "gui", "gui": ("contrast_spin",), "readme": True, "note": "Editing: contrast adjustment"},
    "--saturation": {"surface": "gui", "gui": ("saturation_spin",), "readme": True, "note": "Editing: saturation adjustment"},
    "--sharpness": {"surface": "gui", "gui": ("sharpness_spin",), "readme": True, "note": "Editing: unsharp mask"},
    "--blur": {"surface": "gui", "gui": ("blur_spin",), "readme": True, "note": "Editing: gaussian blur"},
    "--hue": {"surface": "gui", "gui": ("hue_spin",), "readme": True, "note": "Editing: hue rotation"},
    "--grayscale": {"surface": "gui", "gui": ("grayscale_chk",), "readme": True, "note": "Editing: grayscale toggle"},
    "--sepia": {"surface": "gui", "gui": ("sepia_chk",), "readme": True, "note": "Editing: sepia toggle"},
    "--invert": {"surface": "gui", "gui": ("invert_chk",), "readme": True, "note": "Editing: invert toggle"},
    "--vignette": {"surface": "gui", "gui": ("vignette_spin",), "readme": True, "note": "Editing: vignette effect"},
    "--grain": {"surface": "gui", "gui": ("grain_spin",), "readme": True, "note": "Editing: film-grain effect"},
    "--tint": {"surface": "gui", "gui": ("tint_edit",), "readme": True, "note": "Editing: colour tint"},
    "--border": {"surface": "gui", "gui": ("border_width_spin",), "readme": True, "note": "Editing: solid border width"},
    "--border-color": {"surface": "gui", "gui": ("border_color_edit",), "readme": True, "note": "Editing: border colour"},
    "--adjust-preset": {"surface": "gui", "gui": ("edit_preset_combo",), "readme": True, "note": "Editing: named look preset"},
    "--social": {"surface": "gui", "gui": ("social_combo",), "readme": True, "note": "Editing: social-media canvas preset"},
    "--avif-speed": {"surface": "gui", "gui": ("avif_speed_spin",), "readme": True, "note": "AVIF speed"},
    "--avif-codec": {"surface": "gui", "gui": ("avif_codec_combo",), "readme": True, "note": "AVIF codec"},
    "--max-file-size": {"surface": "gui", "gui": ("max_file_size_edit",), "readme": True, "note": "Large input guard"},
    "--max-pixels": {"surface": "gui", "gui": ("max_pixels_spin",), "readme": True, "note": "Decoded pixel budget"},
    "--max-decoded-bytes": {"surface": "gui", "gui": ("max_decoded_bytes_edit",), "readme": True, "note": "Decoded byte budget"},
    "--max-frames": {"surface": "gui", "gui": ("max_frames_spin",), "readme": True, "note": "Decoded frame budget"},
    "--max-decode-seconds": {"surface": "gui", "gui": ("max_decode_seconds_spin",), "readme": True, "note": "Decode time budget"},
    "--register-shell": {"surface": "admin-only", "gui": (), "readme": True, "note": "Install shell integration"},
    "--show-errors": {"surface": "cli-only", "gui": (), "readme": True, "note": "Message box for file manager runs"},
    "--unregister-shell": {"surface": "admin-only", "gui": (), "readme": True, "note": "Remove shell integration"},
    "--use-cache": {"surface": "cli-only", "gui": (), "readme": True, "note": "Headless repeat-run cache"},
    "--clear-cache": {"surface": "admin-only", "gui": (), "readme": True, "note": "Cache maintenance"},
    "--resume": {"surface": "cli-only", "gui": (), "readme": True, "note": "Interrupted CLI journal resume"},
    "--frames": {"surface": "gui", "gui": ("frames_combo",), "readme": True, "note": "Multi-frame handling"},
    "--watch": {"surface": "cli-only", "gui": (), "readme": True, "note": "Directory watch mode"},
    "--watch-interval": {"surface": "cli-only", "gui": (), "readme": True, "note": "Directory watch cadence"},
    "--tone-map": {"surface": "gui", "gui": ("tone_map_combo",), "readme": True, "note": "HDR tone mapping"},
    "--cpu-priority": {"surface": "cli-only", "gui": (), "readme": True, "note": "Process priority for workers"},
    "--use-processes": {"surface": "cli-only", "gui": (), "readme": True, "note": "Executor selection"},
    "--sidecar-history": {"surface": "cli-only", "gui": (), "readme": True, "note": "Per-file reproducibility JSON"},
    "--backend": {"surface": "cli-only", "gui": (), "readme": True, "note": "Experimental backend selection"},
    "--backend-info": {"surface": "admin-only", "gui": (), "readme": True, "note": "Backend capability report"},
    "--backend-benchmark": {"surface": "admin-only", "gui": (), "readme": True, "note": "Optional backend benchmark input"},
    "--format-matrix": {"surface": "admin-only", "gui": (), "readme": True, "note": "Input/output format capability matrix"},
    "--verify-quality": {"surface": "gui", "gui": ("verify_quality_chk",), "readme": True, "note": "External quality metric checks"},
    "--progress": {"surface": "cli-only", "gui": (), "readme": True, "note": "JSON Lines machine-readable progress events"},
    "--when-done": {"surface": "gui", "gui": ("when_done_combo",), "readme": True, "note": "Post-batch action"},
    "--max-memory": {"surface": "cli-only", "gui": (), "readme": True, "note": "RAM pressure warning threshold"},
    "--dedup-warn": {"surface": "cli-only", "gui": (), "readme": True, "note": "Perceptual hash duplicate detection (warn)"},
    "--dedup-skip": {"surface": "cli-only", "gui": (), "readme": True, "note": "Perceptual hash duplicate detection (skip)"},
    "--help": {"surface": "cli-only", "gui": (), "readme": False, "note": "argparse built-in help"},
}


def _parser_long_flags(parser: argparse.ArgumentParser | None = None) -> list[str]:
    """Return every long option exposed by argparse, including --help."""
    parser = parser or _build_parser()
    flags: set[str] = set()
    for action in parser._actions:
        flags.update(opt for opt in action.option_strings if opt.startswith("--"))
    return sorted(flags)


def build_cli_parity_matrix(readme_text: str | None = None) -> list[dict]:
    """Generate parser / GUI / README parity rows for tests and audits."""
    rows = []
    for flag in _parser_long_flags():
        entry = CLI_FLAG_PARITY.get(flag)
        row = {
            "flag": flag,
            "surface": "unmapped",
            "gui": (),
            "readme_required": True,
            "in_readme": None,
            "note": "",
        }
        if entry:
            row.update(entry)
            row["gui"] = tuple(entry.get("gui", ()))
            row["readme_required"] = bool(entry.get("readme", True))
            if readme_text is not None:
                row["in_readme"] = f"`{flag}" in readme_text
        rows.append(row)
    return rows


def _gil_status() -> str:
    """Return 'no-gil', 'gil', or 'unknown' based on the running interpreter."""
    is_gil = getattr(sys, "_is_gil_enabled", None)
    if callable(is_gil):
        return "no-gil" if not is_gil() else "gil"
    return "unknown"


def _log_dep_versions_cli():
    """Print dependency versions to stdout for CLI mode."""
    from PIL import __version__ as pil_ver
    heif_ver = getattr(pillow_heif, "__version__", "unknown")
    print(f"Pillow {pil_ver}, pillow-heif {heif_ver}  [python {sys.version_info[0]}.{sys.version_info[1]} {_gil_status()}]")
    opt_vers = []
    if HAS_RAWPY:
        opt_vers.append(f"rawpy {getattr(rawpy, '__version__', '?')}")
    if HAS_JXL:
        opt_vers.append(f"pillow-jxl {getattr(pillow_jxl, '__version__', '?')}")
    if HAS_EXIFTOOL:
        opt_vers.append(f"exiftool ({EXIFTOOL_PATH})")
    if opt_vers:
        print(f"Optional: {', '.join(opt_vers)}")


_PRESET_ARG_KEYS = (
    "format", "quality", "progressive", "jpegli", "chroma_420", "lossless", "srgb",
    "tiff_compression", "png_level", "prefix", "suffix", "template",
    "strip_metadata", "in_place", "skip_existing", "resize",
    "no_structure", "workers", "no_exiftool", "no_keep_dates", "exclude", "report",
    "only_if_smaller", "dpi", "icc", "xmp_sidecar", "recompress",
    "target_kb", "target_psnr", "target_ssimulacra2", "watermark", "canvas", "canvas_bg",
    "background", "avif_speed", "avif_codec", "max_file_size", "max_pixels", "max_decoded_bytes",
    "max_frames", "max_decode_seconds", "recursive", "dry_run",
    "use_cache", "clear_cache", "resume", "frames", "watch",
    "watch_interval", "tone_map", "cpu_priority", "use_processes", "sidecar_history",
    "backend", "verify_quality", "png_lossy",
    "strip_gps", "strip_device", "brightness", "contrast", "saturation",
    "sharpness", "blur", "hue", "grayscale", "sepia", "invert", "vignette",
    "grain", "tint", "border", "border_color", "social", "adjust_preset",
)

# A typed flag also beats the preset settings that would cancel it out.
_QUALITY_TARGETS = ("target_kb", "target_psnr", "target_ssimulacra2")
_TYPED_FLAG_BEATS = {
    "output": ("in_place",),
    "proof": ("in_place", "watch"),
    "dry_run": ("watch",),
    "watch": ("dry_run", "report", "use_cache", "resume", "frames"),
    "quality": (*_QUALITY_TARGETS, "lossless", "recompress"),
    "recompress": _QUALITY_TARGETS,
    "social": ("canvas",),
    **{target: (*_QUALITY_TARGETS, "lossless", "recompress") for target in _QUALITY_TARGETS},
}


class _CliParser(argparse.ArgumentParser):
    """Argument parser that remembers which flags were typed."""

    def parse_args(self, args=None, namespace=None):
        parsed = super().parse_args(args, namespace)
        defaults = [(action, action.default) for action in self._actions]
        try:
            for action, _default in defaults:
                action.default = argparse.SUPPRESS
            typed, _extra = super().parse_known_args(args, argparse.Namespace())
        finally:
            for action, default in defaults:
                action.default = default
        parsed._typed_flags = frozenset(vars(typed))
        return parsed


def _apply_preset_to_args(args, preset: dict):
    """Fill in preset values for every flag that wasn't typed."""
    norm = normalize_preset(preset)
    if "border_width" in norm:
        norm["border"] = norm["border_width"]
    if "max_decoded_bytes" in norm:
        norm["max_decoded_bytes"] = str(norm["max_decoded_bytes"])  # the flag takes text like 512MB
    typed = set(getattr(args, "_typed_flags", ()))
    for flag in tuple(typed):
        typed.update(_TYPED_FLAG_BEATS.get(flag, ()))
    for key in _PRESET_ARG_KEYS:
        if key in typed or key not in norm or not hasattr(args, key):
            continue
        setattr(args, key, norm[key])
    if norm.get("resize_enabled") is False and "resize" not in typed and hasattr(args, "resize"):
        args.resize = None


HASH_CACHE_PATH = USER_CACHE_DIR / "seen.sqlite"


def _open_state_db(path: Path, kind: str, schema: int, prepare: Callable):
    """Open a small versioned SQLite file. Returns None when it can't be used.

    ``prepare(connection, stored_schema)`` creates or upgrades the tables. A
    damaged file is moved aside, a file from a newer version is left alone.
    """
    import sqlite3
    conn = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0,
                               isolation_level=None, check_same_thread=False)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS imgconverter_meta ("
            " key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        row = conn.execute(
            "SELECT value FROM imgconverter_meta WHERE key = 'schema_version'"
        ).fetchone()
        try:
            stored = 0 if row is None else int(row[0])
        except (TypeError, ValueError, OverflowError):
            raise sqlite3.DatabaseError("invalid schema metadata") from None
        if stored > schema:
            conn.close()
            _diag_log(
                f"{kind} schema v{stored} is newer than supported v{schema}; preserved",
                level="WARNING",
            )
            return None
        prepare(conn, stored)
        if stored != schema:
            conn.execute(
                "INSERT OR REPLACE INTO imgconverter_meta(key, value) VALUES ('schema_version', ?)",
                (str(schema),),
            )
        return conn
    except Exception as exc:
        if conn is not None:
            conn.close()
        # A locked file is only busy. Anything else SQLite rejects is damaged.
        if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
            _quarantine_persisted_state(path, kind)
            _diag_log(f"{kind} open failed: corrupt database", level="WARNING")
        else:
            _diag_log(f"{kind} open failed: {exc}", level="WARNING")
        return None


def _open_hash_cache():
    """Open the conversion cache. Returns None on failure."""
    def prepare(conn, _stored):
        # Version 1 never recorded where an output went, so its rows prove nothing.
        conn.execute("DROP TABLE IF EXISTS seen")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS converted ("
            " src_hash TEXT, preset_hash TEXT, src BLOB, dst BLOB, dst_hash TEXT,"
            " dst_size INTEGER, ts INTEGER, PRIMARY KEY (src_hash, preset_hash, src))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS converted_output ON converted (dst_hash, preset_hash)"
        )

    return _open_state_db(HASH_CACHE_PATH, "hash cache", HASH_CACHE_SCHEMA, prepare)


def _path_blob(path: Path) -> bytes:
    """A path as bytes, so names that aren't valid Unicode can be stored too."""
    return os.fsencode(str(path))


def _name_blob(path: Path) -> bytes:
    """Like _path_blob, but equal for names the file system treats as equal."""
    return os.fsencode(os.path.normcase(str(path)))


def _cached_output_exists(conn, src: Path, preset_hash: str, *, in_place: bool) -> bool:
    """True when this source was converted before and the output is still there."""
    digest = _file_sha256(src)
    rows = conn.execute(
        "SELECT src, dst, dst_size FROM converted WHERE src_hash = ? AND preset_hash = ?",
        (digest, preset_hash),
    ).fetchall()
    # The row for this very file decides. Without one, an identical photo counts.
    own = [row for row in rows if row[0] == _name_blob(src)]
    for _src, dst, size in own or rows:
        try:
            if os.stat(os.fsdecode(dst)).st_size == size:
                return True
        except OSError:
            continue
    # In place, the file itself may be an earlier output.
    return in_place and conn.execute(
        "SELECT 1 FROM converted WHERE dst_hash = ? AND preset_hash = ? LIMIT 1",
        (digest, preset_hash),
    ).fetchone() is not None


def _remember_conversion(conn, result: "ConvertResult", preset_hash: str) -> None:
    original = _original_file(result)
    if original is None or result.dst is None:
        return
    conn.execute(
        "INSERT OR REPLACE INTO converted "
        "(src_hash, preset_hash, src, dst, dst_hash, dst_size, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_file_sha256(original), preset_hash, _name_blob(result.src), _path_blob(result.dst),
         _file_sha256(result.dst), result.dst.stat().st_size, int(time.time())),
    )


def _file_sha256(path: Path) -> str:
    """SHA-256 of file contents, streamed."""
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _preset_hash(*parts) -> str:
    """Stable hash of the conversion preset (format, quality, resize, etc.)."""
    import hashlib
    payload = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


QUEUE_STATE_PATH = USER_CACHE_DIR / "queue.json"
BATCH_JOURNAL_SCHEMA = 2
# ImgConverter 3.9 and older kept one journal here. Newer ones have a file per
# batch in the "journals" folder beside it.
BATCH_JOURNAL_PATH = USER_CACHE_DIR / "batch-journal.json"
_BATCH_JOURNALS_KEPT = 20
_BATCH_JOURNAL_TERMINAL_STATES = frozenset({"committed", "source_deleted", "skipped", "deferred"})
_BATCH_JOURNAL_UNFINISHED_STATES = frozenset({"queued", "converting", "prepared", "validated"})
_BATCH_JOURNAL_LOCK = threading.RLock()


# One machine-readable contract covers every app-owned persisted format.  The
# policy text is intentionally short because it is also exported in support
# bundles for upgrade diagnostics.
PERSISTED_STATE_SCHEMAS = {
    "settings": {
        "schema_version": SETTINGS_SCHEMA,
        "storage": "QSettings",
        "legacy_versions": [0, 1, 2, 3],
        "migration": "coerce legacy format indexes and stamp the current version",
        "newer": "use defaults and preserve the newer QSettings document",
        "corrupt": "use defaults; QSettings keeps unrelated keys",
    },
    "presets": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "storage": "JSON",
        "legacy_versions": [0, 1],
        "migration": "normalize legacy GUI/CLI fields and write schema_version",
        "newer": "ignore the file and preserve it for a newer application",
        "corrupt": "quarantine the file and continue with other presets",
    },
    "preset_bundle": {
        "schema_version": PRESET_SCHEMA_VERSION,
        "storage": "external JSON",
        "legacy_versions": [0, 1],
        "migration": "normalize on import and write a current user preset",
        "newer": "reject the import without modifying the source bundle",
        "corrupt": "reject the external input without quarantining it",
    },
    "batch_history": {
        "schema_version": BATCH_HISTORY_SCHEMA,
        "storage": "JSON",
        "legacy_versions": [0],
        "migration": "wrap legacy record lists in a schema-tagged document",
        "newer": "read as empty and preserve the newer history",
        "corrupt": "quarantine before accepting a replacement history",
    },
    "watch_profiles": {
        "schema_version": WATCH_PROFILES_SCHEMA,
        "storage": "JSON",
        "legacy_versions": [0],
        "migration": "wrap legacy profile lists in a schema-tagged document",
        "newer": "ignore the file and preserve it",
        "corrupt": "quarantine and return no profiles",
    },
    "plugin_trust": {
        "schema_version": PLUGIN_TRUST_SCHEMA,
        "storage": "JSON",
        "legacy_versions": [0, 1],
        "migration": "preserve trust hashes and rewrite schema 1 records with the canonical schema_version key",
        "newer": "ignore the manifest and preserve it",
        "corrupt": "quarantine and require trust decisions again",
    },
    "queue": {
        "schema_version": QUEUE_SCHEMA,
        "storage": "JSON",
        "legacy_versions": [0],
        "migration": "stamp the queue snapshot with schema_version",
        "newer": "do not resume it and preserve the newer snapshot",
        "corrupt": "quarantine and require a fresh queue or journal",
    },
    "batch_journal": {
        "schema_version": BATCH_JOURNAL_SCHEMA,
        "storage": "JSON Lines, one file per batch",
        "legacy_versions": [0, 1],
        "migration": "read an older journal as it is and continue it in a new file",
        "newer": "do not resume it and preserve the newer journal",
        "corrupt": "quarantine and require a fresh batch",
    },
    "hash_cache": {
        "schema_version": HASH_CACHE_SCHEMA,
        "storage": "SQLite",
        "legacy_versions": [0, 1],
        "migration": "start over, because older rows don't say where the output went",
        "newer": "do not open the cache and preserve it",
        "corrupt": "quarantine and continue without cache acceleration",
    },
    "watch_state": {
        "schema_version": WATCH_STATE_SCHEMA,
        "storage": "SQLite",
        "legacy_versions": [],
        "migration": "none",
        "newer": "preserve it and leave photos already in an in-place folder alone",
        "corrupt": "quarantine and leave photos already in an in-place folder alone",
    },
}


@functools.lru_cache(maxsize=1 << 17)
def _journal_path_key(path: Path) -> str:
    """Hash a path for local journal correlation without storing the path."""
    normalized = str(Path(path).resolve(strict=False)).casefold()
    return _preset_hash(normalized)


def _journal_source_identity(src: Path) -> dict:
    """Return a privacy-preserving source identity for the local journal."""
    identity = {"key": _journal_path_key(src)}
    try:
        stat = src.stat()
        identity.update({"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)})
    except OSError:
        identity.update({"size": None, "mtime_ns": None})
    return identity


def _journal_output_ref(opts: ConvertOptions, path: Path | None) -> str | None:
    """Store output/temp paths relative to the batch root, never absolute paths."""
    if path is None:
        return None
    root = opts.journal_output_root
    if root is None:
        return None
    try:
        relative = Path(path).relative_to(root)
        if ".." not in relative.parts:
            return relative.as_posix()
    except ValueError:
        pass
    try:
        relative = Path(path).resolve(strict=False).relative_to(
            Path(root).resolve(strict=False)
        )
    except (OSError, ValueError):
        return None
    return relative.as_posix()


def _journal_ref_path(root: Path | None, reference: str | None) -> Path | None:
    """Resolve a journal-relative path while rejecting corrupted traversal refs."""
    if root is None or not reference:
        return None
    candidate = Path(reference)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        resolved_root = Path(root).resolve(strict=False)
        resolved = (resolved_root / candidate).resolve(strict=False)
        if not resolved.is_relative_to(resolved_root):
            return None
        return resolved
    except (OSError, ValueError):
        return None


def _batch_journal_path(batch_id: str) -> Path:
    return BATCH_JOURNAL_PATH.with_name("journals") / f"{batch_id}.jsonl"


def _new_batch_id() -> str:
    return f"{int(time.time())}-{secrets.token_hex(6)}"


def _lock_journal_file(file) -> None:
    """Mark a journal as in use until its file is closed. Raises OSError if it already is."""
    if os.name == "nt":
        import msvcrt
        # Far past the end, because a locked byte can't be read by anyone else.
        os.lseek(file.fileno(), 1 << 30, os.SEEK_SET)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


class _OpenJournal:
    """The journal of a batch that is running in this process."""

    def __init__(self, path: Path):
        self.path = path
        self.journal: dict = {}
        self.file = open(path, "a+b", buffering=0)
        try:
            _lock_journal_file(self.file)
            if self.file.seek(0, os.SEEK_END):
                self.file.seek(-1, os.SEEK_END)
                if self.file.read(1) != b"\n":
                    self.file.write(b"\n")  # a crash cut the last line off
        except OSError:
            self.file.close()
            raise

    def write(self, change: dict) -> None:
        self.file.write(json.dumps(change, separators=(",", ":"), default=str).encode("utf-8") + b"\n")

    def close(self) -> None:
        self.file.close()


_OPEN_JOURNALS: dict[str | None, _OpenJournal] = {}


def _journal_in_use(path: Path) -> bool:
    """True while a batch is still writing this journal, in this process or another."""
    if path == BATCH_JOURNAL_PATH:
        return False
    try:
        _OpenJournal(path).close()
        return False
    except OSError:
        return True


def _batch_journals() -> list[Path]:
    """Every batch journal on this PC, newest first."""
    dated = []
    for path in [*BATCH_JOURNAL_PATH.with_name("journals").glob("*.jsonl"), BATCH_JOURNAL_PATH]:
        try:
            dated.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    return [path for _mtime, path in sorted(dated, reverse=True)]


def _load_batch_journal(path: Path, *, start_only: bool = False) -> dict | None:
    """Read a batch journal, with every change noted since the batch started.

    ``start_only`` leaves the files out, which is enough to tell whose it is.
    """
    path = Path(path)
    if path.suffix != ".jsonl":
        data, status, _schema = _read_persisted_json(path, "batch journal", 1)
        if status in {"missing", "unsupported", "corrupt", "unreadable"}:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("files", {}), dict):
            _quarantine_persisted_state(path, "batch journal")
            _diag_log("batch journal load failed: invalid files shape", level="WARNING")
            return None
        return {"files": {}, **data, "schema_version": BATCH_JOURNAL_SCHEMA}

    try:
        with open(path, "rb") as file:
            lines = [file.readline()] if start_only else file.read().split(b"\n")
    except OSError:
        return None
    changes = []
    for line in lines:
        try:
            changes.append(json.loads(line))
        except ValueError:
            changes.append(None)  # cut off by a crash, or the end of the file
    journal = changes[0]
    if not isinstance(journal, dict) or not isinstance(journal.get("schema_version"), int):
        _quarantine_persisted_state(path, "batch journal")
        return None
    if journal["schema_version"] > BATCH_JOURNAL_SCHEMA:
        return None
    records: dict[str, dict] = {}
    for change in changes[1:]:
        if not isinstance(change, dict):
            continue
        key = change.pop("key", None)
        if key is not None:
            records.setdefault(key, {}).update(change)
        elif isinstance(change.get("files"), dict):
            records.update(change["files"])
        else:
            journal.update(change)
    journal["files"] = records
    return journal


def _write_batch_journal(journal: dict) -> Path:
    """Write a new journal file: what the batch is, its job, and its files."""
    path = _batch_journal_path(journal["batch_id"])
    start = {key: value for key, value in journal.items() if key not in {"files", "job"}}
    lines = [start, {"files": journal["files"]}]
    if journal.get("job"):
        lines.append({"job": journal["job"]})
    _write_text_atomic(path, "".join(
        json.dumps(line, separators=(",", ":"), default=str) + "\n" for line in lines
    ))
    return path


def _open_batch_journal(path: Path) -> dict | None:
    """Continue a journal. None when it can't be read or another batch is writing it."""
    path = Path(path)
    if path.suffix != ".jsonl":
        journal = _load_batch_journal(path)
        if journal is None:
            return None
        older, path = path, _write_batch_journal({**journal, "batch_id": _new_batch_id()})
        older.unlink(missing_ok=True)
    try:
        opened = _OpenJournal(path)
    except OSError:
        return None
    journal = _load_batch_journal(path)
    if journal is None:
        opened.close()
        return None
    opened.journal = journal
    _OPEN_JOURNALS[journal["batch_id"]] = opened
    opened.write({"status": "running"})
    return journal


def _delete_batch_journal(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _diag_log(f"batch journal could not be deleted: {exc}", level="WARNING")


def _start_batch_journal(
    input_dir: Path,
    output_dir: Path,
    args,
    preset_hash: str,
    files: list[Path],
    job: dict | None = None,
) -> dict:
    """Create a new journal before any worker starts.

    It holds hashes instead of paths, except for a batch from the window: that
    one is offered again after a crash, so its ``job`` and files are stored.
    """
    in_place = bool(getattr(args, "in_place", False))
    records = {}
    for path in files:
        record = {"source": _journal_source_identity(path), "state": "queued"}
        if in_place:
            record["source_delete"] = "pending"
        if job:
            record["path"] = str(path)
        records[_journal_path_key(path)] = record
    path = _write_batch_journal({
        "schema_version": BATCH_JOURNAL_SCHEMA,
        "batch_id": _new_batch_id(),
        "app_version": APP_VERSION,
        "created": int(time.time()),
        "status": "running",
        "input_key": _journal_path_key(input_dir),
        "output_key": _journal_path_key(output_dir),
        "preset_hash": preset_hash,
        "in_place": in_place,
        "window": bool(job),
        "files": records,
        "job": job,
    })
    journal = _open_batch_journal(path)
    if journal is None:
        raise OSError(errno.EIO, "the batch journal can't be opened", str(path))
    for old in _batch_journals()[_BATCH_JOURNALS_KEPT:]:
        if not _journal_in_use(old):
            _delete_batch_journal(old)
    return journal


def _journal_transition(
    opts: ConvertOptions | None,
    src: Path,
    state: str,
    *,
    output: Path | None = None,
    outputs: list[Path] | None = None,
    temp: Path | None = None,
    result: ConvertResult | None = None,
    error: str | None = None,
    error_code: int | None = None,
    source_delete: str | None = None,
    clear_temp: bool = False,
) -> None:
    """Note one step of a conversion in the journal of its batch."""
    opened = _OPEN_JOURNALS.get(opts.journal_batch_id) if opts and opts.journal_batch_id else None
    if opened is None:
        return
    try:
        key = _journal_path_key(src)
        record = opened.journal["files"].get(key)
        change: dict = {"state": state}
        if record is None:
            record = {}
            change["source"] = _journal_source_identity(src)
        if state == "converting":
            # Nothing an earlier try wrote down counts for this one.
            change.update(dict.fromkeys((
                "output_ref", "output_refs", "artifacts", "validated_ref", "validated_sha256",
                "validated_size", "output_sha256", "output_size", "error", "error_code",
            )))
        if output is not None:
            change["output_ref"] = _journal_output_ref(opts, output)
        if outputs is not None:
            change["output_refs"] = [
                reference for path in outputs
                if (reference := _journal_output_ref(opts, path)) is not None
            ]
        if temp is not None:
            change["temp_ref"] = _journal_output_ref(opts, temp)
        elif clear_temp:
            change["temp_ref"] = None
        if source_delete is not None:
            change["source_delete"] = source_delete
        if error is not None:
            change["error"] = str(error)[:1000]
        if error_code is not None:
            change["error_code"] = int(error_code)
        if result is not None:
            change["error"] = str(result.error)[:1000] if result.error else None
            change["error_code"] = result.error_code
            if result.dst:
                change["output_ref"] = _journal_output_ref(opts, result.dst)
            if result.src_deleted:
                change["source_delete"] = "deleted"
            elif source_delete is None and record.get("source_delete") == "pending":
                change["source_delete"] = "retained"
        if state in {"validated", "committed", "source_deleted", "skipped"}:
            known = record.get("artifacts") or [
                {"size": record.get("validated_size"), "sha256": record.get("validated_sha256")}
            ]
            made = outputs
            if made is None:
                made = [
                    temp if temp is not None and temp.exists() else output
                    or _journal_ref_path(
                        opts.journal_output_root, change.get("output_ref") or record.get("output_ref"),
                    )
                ]
            artifacts = []
            for number, path in enumerate(made):
                if path is None or not path.is_file():
                    continue
                size = int(path.stat().st_size)
                # The finished file only gets its name after it was checked. Hash it once.
                before = known[number] if number < len(known) else {}
                digest = before.get("sha256") if before.get("size") == size else None
                artifacts.append({
                    "ref": _journal_output_ref(opts, path),
                    "sha256": digest or _file_sha256(path),
                    "size": size,
                })
            if outputs is not None:
                change["artifacts"] = artifacts
            if artifacts:
                change["validated_ref"] = artifacts[0]["ref"]
                change["validated_sha256"] = change["output_sha256"] = artifacts[0]["sha256"]
                change["validated_size"] = change["output_size"] = artifacts[0]["size"]
        change = {
            name: value for name, value in change.items()
            if name not in record and value is not None or name in record and record[name] != value
        }
        if not change:
            return
        with _BATCH_JOURNAL_LOCK:
            opened.journal["files"].setdefault(key, record).update(change)
            opened.write({"key": key, **change})
    except Exception as exc:
        _diag_log(f"batch journal transition failed for {src.name}: {exc}", level="WARNING")


def _journal_result_state(result: ConvertResult) -> str:
    if result.skipped and any(
        warning.startswith("only-if-smaller:") for warning in result.warnings
    ):
        return "deferred"
    if result.skipped:
        return "skipped"
    if result.success:
        return "source_deleted" if result.src_deleted else "committed"
    return "failed"


def _journal_record_result(opts: ConvertOptions | None, result: ConvertResult) -> None:
    """Persist a parent-process result, including process-pool conversions."""
    source_delete = None
    if result.success and opts and opts.in_place:
        if result.src_deleted:
            source_delete = "deleted"
        elif result.src_replaced:
            source_delete = "replaced"
        else:
            source_delete = "retained"
    _journal_transition(
        opts, result.src, _journal_result_state(result),
        result=result, source_delete=source_delete,
    )


def _set_batch_journal_status(opts: ConvertOptions | None, status: str) -> None:
    """Note how the batch ended and let go of its journal, which stays for --resume."""
    opened = _OPEN_JOURNALS.pop(opts.journal_batch_id, None) if opts and opts.journal_batch_id else None
    if opened is None:
        return
    try:
        with _BATCH_JOURNAL_LOCK:
            opened.write({"status": str(status)})
    except OSError as exc:
        _diag_log(f"batch journal status update failed: {exc}", level="WARNING")
    finally:
        opened.close()


def _journal_files_left(journal: dict) -> list[Path]:
    """Files of a batch from the window that never got their turn, in their order."""
    return [
        Path(record["path"]) for record in journal.get("files", {}).values()
        if record.get("path") and record.get("state") in _BATCH_JOURNAL_UNFINISHED_STATES
    ]


def _unfinished_window_batch() -> tuple[Path, list[Path]] | None:
    """The journal and remaining files of the newest batch the window didn't finish."""
    for path in _batch_journals():
        if path == BATCH_JOURNAL_PATH or _journal_in_use(path):
            continue
        start = _load_batch_journal(path, start_only=True)
        if not start or not start.get("window"):
            continue
        files = _journal_files_left(_load_batch_journal(path) or {})
        if files:
            return path, files
        _delete_batch_journal(path)
    return None


def _number_files(resumed_batch: str | None, files: list[Path]) -> list[tuple[int, Path]]:
    """Number files for {seq}. In a resumed batch they keep the numbers they had."""
    opened = _OPEN_JOURNALS.get(resumed_batch) if resumed_batch else None
    if opened is None:
        return list(enumerate(files, start=1))
    places = {key: number for number, key in enumerate(opened.journal["files"], start=1)}
    return [
        (places.setdefault(_journal_path_key(path), len(places) + 1), path) for path in files
    ]


def _options_to_job(opts: ConvertOptions) -> dict:
    """The options of a batch as plain JSON values."""
    job = {}
    for item in dataclass_fields(opts):
        value = getattr(opts, item.name)
        if item.name == "before_publish" or item.name.startswith("journal_") or value is None:
            continue
        if isinstance(value, Path):
            value = str(value)
        elif isinstance(value, frozenset):
            value = sorted(value)
        job[item.name] = value
    return job


def _options_from_job(job: dict) -> ConvertOptions:
    known = {item.name for item in dataclass_fields(ConvertOptions)}
    values = {
        name: tuple(value) if isinstance(value, list) else value
        for name, value in job.items() if name in known
    }
    if values.get("base_dir"):
        values["base_dir"] = Path(values["base_dir"])
    values["strip_fields"] = frozenset(values.get("strip_fields", ()))
    return ConvertOptions(**values)


def _journal_entry_is_terminal_and_valid(
    entry: dict, src: Path, output_root: Path,
) -> bool:
    """Verify a terminal journal record before removing a source from resume."""
    state = entry.get("state")
    if state not in _BATCH_JOURNAL_TERMINAL_STATES:
        return False
    source = entry.get("source") or {}
    source_deleted = state == "source_deleted" and entry.get("source_delete") == "deleted"
    try:
        stat = src.stat()
    except OSError:
        stat = None
    if stat is None and not source_deleted:
        return False
    if stat is not None:
        if source.get("size") is not None and int(source["size"]) != int(stat.st_size):
            return False
        if source.get("mtime_ns") is not None and int(source["mtime_ns"]) != int(stat.st_mtime_ns):
            return False
        if source.get("sha256"):
            try:
                if _file_sha256(src) != source["sha256"]:
                    return False
            except OSError:
                return False
    output_refs = entry.get("output_refs")
    if output_refs is not None:
        if not output_refs:
            return state in {"skipped", "deferred"}
        artifacts = entry.get("artifacts") or []
        if len(artifacts) != len(output_refs):
            return False
        for artifact in artifacts:
            output_path = _journal_ref_path(output_root, artifact.get("ref"))
            if output_path is None or not output_path.is_file():
                return False
            try:
                if int(output_path.stat().st_size) != int(artifact.get("size")):
                    return False
                if _file_sha256(output_path) != artifact.get("sha256"):
                    return False
            except (OSError, TypeError, ValueError):
                return False
        return True
    if state in {"skipped", "deferred"}:
        output_ref = entry.get("output_ref")
        if output_ref is None:
            return True
        output_path = _journal_ref_path(output_root, output_ref)
        return output_path is not None and output_path.exists()
    output_path = _journal_ref_path(output_root, entry.get("output_ref"))
    if output_path is None or not output_path.is_file():
        return False
    expected_size = entry.get("output_size")
    expected_hash = entry.get("output_sha256")
    try:
        if expected_size is not None and int(output_path.stat().st_size) != int(expected_size):
            return False
        return not expected_hash or _file_sha256(output_path) == expected_hash
    except OSError:
        return False


def _journal_resume_matches(
    journal: dict | None,
    input_dir: Path,
    output_dir: Path,
    preset_hash: str,
) -> bool:
    return bool(
        journal
        and journal.get("schema_version") == BATCH_JOURNAL_SCHEMA
        and journal.get("input_key") == _journal_path_key(input_dir)
        and journal.get("output_key") == _journal_path_key(output_dir)
        and journal.get("preset_hash") == preset_hash
    )


def _journal_resume_filter(
    journal: dict,
    files: list[Path],
    output_dir: Path,
) -> tuple[list[Path], list[Path]]:
    """Return resumable pending files and incomplete files needing repair/retry."""
    records = journal.get("files", {})
    finished = {
        (artifact.get("size"), artifact.get("sha256"))
        for entry in records.values()
        if entry.get("state") in {"validated", "committed", "source_deleted"}
        for artifact in entry.get("artifacts") or [
            {"size": entry.get("validated_size"), "sha256": entry.get("validated_sha256")}
        ]
    }
    sizes = {size for size, _digest in finished}

    def is_finished_output(path: Path | None) -> bool:
        try:
            return (
                path is not None and path.stat().st_size in sizes
                and (path.stat().st_size, _file_sha256(path)) in finished
            )
        except OSError:
            return False

    pending: list[Path] = []
    ambiguous: list[Path] = []
    for path in files:
        entry = records.get(_journal_path_key(path))
        if entry and _journal_entry_is_terminal_and_valid(entry, path, output_dir):
            continue
        # In place, outputs sit between the sources and may even have their names.
        if is_finished_output(path):
            continue
        # Stopped right after the output got its name, before that was noted.
        if entry and entry.get("state") == "validated" and is_finished_output(
            _journal_ref_path(output_dir, entry.get("output_ref"))
        ):
            continue
        if entry and entry.get("state") in {"converting", "prepared", "validated"}:
            ambiguous.append(path)
        pending.append(path)
    return pending, ambiguous


def _cli_recipe_hash(args, output_dir: Path, resize_mode: str, resize_value: int) -> str:
    """Hash every CLI setting that can change a conversion result.

    Only settings that differ from their default count. An update that adds an
    option must not make a watched folder look new.
    """
    no_effect = {
        "clear_cache", "cpu_priority", "dry_run", "exclude", "install_deps", "max_decode_seconds",
        "max_decoded_bytes", "max_file_size", "max_frames", "max_memory", "max_pixels", "output",
        "preset", "progress", "proof", "recursive", "report", "resume", "use_cache",
        "use_processes", "watch", "watch_interval", "when_done", "workers",
    }
    defaults = vars(_build_parser().parse_args([]))
    recipe = {
        key: value for key, value in vars(args).items()
        if key not in no_effect and not key.startswith("_")
        and value != defaults.get(key) and (key in defaults or value)
    }
    # The same folder can be typed in many ways.
    if recipe.get("input"):
        recipe["input"] = os.path.normcase(str(Path(recipe["input"]).resolve(strict=False)))
    recipe.update({
        "resolved_output": os.path.normcase(str(output_dir.resolve(strict=False))),
        "resize_mode": resize_mode,
        "resize_value": resize_value,
    })
    return _preset_hash(recipe)


def _save_queue_state(input_dir: Path, output_dir: Path, args, pending: list[Path],
                       done: list[str], failed: list[str]):
    """Persist the in-flight queue so a Ctrl-C / power-cycle can resume."""
    try:
        USER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        state = {
            "ts": int(time.time()),
            "version": APP_VERSION,
            "schema_version": QUEUE_SCHEMA,
            "input": str(input_dir),
            "output": str(output_dir),
            "format": getattr(args, "format", None),
            "quality": getattr(args, "quality", None),
            "journal_schema": BATCH_JOURNAL_SCHEMA,
            "journal_batch_id": getattr(args, "_journal_batch_id", None),
            "preset_hash": getattr(args, "_journal_preset_hash", None),
            "pending": [str(p) for p in pending],
            "done": sorted(done),
            "failed": sorted(failed),
        }
        if (newer := _newer_state_on_disk(QUEUE_STATE_PATH, QUEUE_SCHEMA)) is not None:
            _diag_log(f"queue was saved by a newer version (format {newer}); left unchanged",
                      level="WARNING")
            return
        _write_text_atomic(QUEUE_STATE_PATH, json.dumps(state, indent=2) + "\n")
    except Exception as e:
        _diag_log(f"queue save failed: {e}", level="WARNING")


def _load_queue_state() -> dict | None:
    data, status, _schema = _read_persisted_json(
        QUEUE_STATE_PATH,
        "queue",
        QUEUE_SCHEMA,
    )
    if status in {"missing", "unsupported", "corrupt", "unreadable"} or not isinstance(data, dict):
        return None
    state = dict(data)
    changed = False
    for key in ("pending", "done", "failed"):
        if not isinstance(state.get(key, []), list):
            state[key] = []
            changed = True
    if status == "legacy":
        state["schema_version"] = QUEUE_SCHEMA
        changed = True
    if changed:
        try:
            _write_text_atomic(
                QUEUE_STATE_PATH,
                json.dumps(state, indent=2, sort_keys=True, default=str) + "\n",
            )
        except OSError:
            _diag_log("queue migration write failed", level="WARNING")
    return state


def _clear_queue_state():
    try:
        QUEUE_STATE_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def _prune_watch_state(*tables: set | dict) -> int:
    """Drop files that are gone from the watch loop's notes, so they can come back."""
    removed = 0
    for path in set().union(*tables):
        try:
            if path.exists():
                continue
        except OSError:
            continue
        for table in tables:
            if isinstance(table, set):
                table.discard(path)
            else:
                table.pop(path, None)
        removed += 1
    return removed


def _watch_error_is_transient(error_code: int | None) -> bool:
    """Return whether a watch conversion error is worth retrying."""
    transient = {errno.EAGAIN, errno.EBUSY, errno.EINTR}
    if hasattr(errno, "ETIMEDOUT"):
        transient.add(errno.ETIMEDOUT)
    return error_code in transient


# These clear up without the photo changing: a file that's still in use, a full
# disk, an output drive or share that's away for a while.
_WATCH_WAIT_ERRORS = frozenset(
    getattr(errno, name) for name in (
        "EACCES", "EPERM", "ENOENT", "ENOSPC", "EDQUOT", "EROFS", "EIO", "ESTALE",
        "ENETDOWN", "ENETUNREACH", "EHOSTDOWN", "EHOSTUNREACH",
    ) if hasattr(errno, name)
)

WATCH_STATE_PATH = USER_CACHE_DIR / "watch-state.sqlite"


class _WatchRecords:
    """What a watched folder already converted, kept between runs.

    Sources are matched by name, size and modified time. Files this app wrote
    into an in-place folder are matched by size and modified time alone, so a
    converted photo isn't converted again after it's renamed or copied.
    """

    def __init__(self, folder: Path, output_dir: Path, *, in_place: bool, recipe: str = ""):
        self._folder = folder
        self._in_place = in_place
        self._recipe = recipe
        root = os.path.normcase(str(folder.resolve(strict=False)))
        self._watch = os.fsencode(root)
        if not in_place:
            self._watch += b"\0" + _name_blob(output_dir.resolve(strict=False))
        self._files: dict[bytes, tuple[int, int, str, bool]] = {}
        self._outputs: set[tuple[int, int]] = set()
        self._db = self._open()
        self.lost = self._db is None or not self._load(root)
        if self.lost and not WATCH_STATE_PATH.exists():
            self._db = self._open()  # the damaged file was moved aside

    def _load(self, root: str) -> bool:
        import sqlite3
        try:
            for name, size, mtime, used, own in self._db.execute(
                "SELECT name, size, mtime_ns, recipe, own FROM files WHERE watch = ?", (self._watch,)
            ):
                self._files[name] = (size, mtime, used, bool(own))
            if self._in_place:
                # Watching a folder and later its parent or a subfolder is still the same photos.
                for watch, size, mtime in self._db.execute("SELECT watch, size, mtime_ns FROM outputs"):
                    other = os.fsdecode(watch)
                    if _is_same_or_inside(root, other) or _is_same_or_inside(other, root):
                        self._outputs.add((size, mtime))
            return True
        except sqlite3.DatabaseError as exc:
            _diag_log(f"watch records unreadable: {exc}", level="WARNING")
            self.close()
            _quarantine_persisted_state(WATCH_STATE_PATH, "watch records")
            return False

    @staticmethod
    def _open():
        def prepare(conn, _stored):
            conn.execute(
                "CREATE TABLE IF NOT EXISTS files (watch BLOB, name BLOB, size INTEGER,"
                " mtime_ns INTEGER, recipe TEXT, own INTEGER, PRIMARY KEY (watch, name))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS outputs (watch BLOB, size INTEGER, mtime_ns INTEGER,"
                " PRIMARY KEY (watch, size, mtime_ns))"
            )

        return _open_state_db(WATCH_STATE_PATH, "watch records", WATCH_STATE_SCHEMA, prepare)

    def _save(self, statement: str, values: tuple) -> None:
        if self._db is None:
            return
        import sqlite3
        try:
            self._db.execute(statement, values)
        except sqlite3.Error as exc:
            raise OSError(
                errno.EAGAIN, f"the record of converted photos couldn't be saved ({exc})"
            ) from exc

    def _name(self, path: Path) -> bytes:
        try:
            path = path.relative_to(self._folder)
        except ValueError:
            pass
        return _name_blob(path)

    def state(self, path: Path, stamp: tuple[int, int]) -> str:
        """"" to convert, "done" when nothing changed, "changed" for own output edited since."""
        if stamp in self._outputs:
            return "done"
        row = self._files.get(self._name(path))
        if row is None:
            return ""
        size, mtime, recipe, own = row
        if own:
            return "changed"
        return "done" if (size, mtime) == stamp and recipe == self._recipe else ""

    def expect(self, finished: Path) -> None:
        """Record an in-place output before it gets its real name.

        Written first, so a crash right after can't make the next run convert it again.
        """
        self._own_stamp(_file_fingerprint(finished))

    def _own_stamp(self, stamp: tuple[int, int] | None) -> None:
        if stamp is None or stamp in self._outputs:
            return
        self._save("INSERT OR IGNORE INTO outputs VALUES (?, ?, ?)", (self._watch, *stamp))
        self._outputs.add(stamp)

    def _set(self, path: Path, stamp: tuple[int, int] | None, own: bool) -> None:
        if stamp is None:
            return
        name = self._name(path)
        row = (*stamp, self._recipe, own)
        self._save("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?)",
                   (self._watch, name, *row[:3], int(own)))
        self._files[name] = row

    def adopt(self, path: Path) -> None:
        """Treat a file as an earlier output, for when the record was lost."""
        stamp = _file_fingerprint(path)
        self._own_stamp(stamp)
        self._set(path, stamp, own=True)

    def remember(self, src: Path, before: tuple[int, int] | None, result: "ConvertResult") -> None:
        """Record a finished source, as it was before the conversion."""
        if self._in_place and result.success:
            for path in dict.fromkeys([*result.written, *([result.dst] if result.dst else [])]):
                self.adopt(path)
        if not (result.src_deleted or result.src_replaced):
            self._set(src, before, own=False)

    def forget_missing(self, found: list[Path]) -> None:
        """Forget files that were deleted, so the same name can arrive again."""
        for name in self._files.keys() - {self._name(path) for path in found}:
            self.forget(self._folder / os.fsdecode(name))

    def forget_outputs(self) -> None:
        """The folder is a new one, so names in it say nothing about earlier outputs."""
        for name in [name for name, row in self._files.items() if row[3]]:
            self._drop(name)

    def forget(self, path: Path) -> None:
        try:
            path.lstat()
            return
        except FileNotFoundError:
            if not self._folder.is_dir():  # the drive or share is away
                return
        except OSError:
            return
        self._drop(self._name(path))

    def _drop(self, name: bytes) -> None:
        if self._files.pop(name, None) is not None:
            try:
                self._save("DELETE FROM files WHERE watch = ? AND name = ?", (self._watch, name))
            except OSError as exc:
                _diag_log(str(exc), level="WARNING")

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None


def _is_same_or_inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _being_written(path: Path) -> bool:
    """True while another program holds the file open for writing. Windows only."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    generic_read, share_read_and_delete, open_existing = 0x80000000, 0x1 | 0x4, 3
    handle = kernel32.CreateFileW(
        str(path), generic_read, share_read_and_delete, None, open_existing, 0, None,
    )
    if handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() == 32  # ERROR_SHARING_VIOLATION
    kernel32.CloseHandle(handle)
    return False


class _FolderWatch:
    """Converts photos as they arrive in one folder, until Ctrl-C.

    File events come from watchdog when it's installed. Without it, the folder is
    listed again on every round. A file is only converted once its size and
    modified time stay the same for a round.
    """

    FULL_SCAN_SECONDS = 300  # events can get lost, so everything is listed now and then
    MAX_RETRIES = 3
    MAX_DELAY = 300

    def __init__(self, args, input_dir: Path, output_dir: Path,
                 resize_mode: str, resize_value: int):
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.recursive = bool(args.recursive)
        self.interval = max(1.0, float(getattr(args, "watch_interval", 2.0)))
        self.in_place = bool(getattr(args, "in_place", False))
        self.supported = get_supported_extensions()
        self.records = _WatchRecords(
            input_dir, output_dir, in_place=self.in_place,
            recipe=_cli_recipe_hash(args, output_dir, resize_mode, resize_value),
        )
        self.opts = _build_convert_options(args, resize_mode=resize_mode,
                                           resize_value=resize_value, input_dir=input_dir)
        if self.in_place:
            self.opts = replace(self.opts, before_publish=self.records.expect)
        output_root = output_dir.resolve(strict=False)
        self._output_root = (
            output_root if not self.in_place and _path_is_within(output_root, input_dir) else None
        )
        self._processed = 0
        self._settling: dict[Path, tuple[int, int]] = {}
        self._retry: dict[Path, tuple[int, float]] = {}
        self._failed: dict[Path, tuple[int, int]] = {}
        self._told: dict[Path, tuple[int, int]] = {}
        self._pending: set[Path] = set()
        self._lock = threading.Lock()
        self._folder_id = self._last_folder_id = self._identity()
        self._observer = None
        self._observer_started = -math.inf
        self._polling_only = False
        self._next_full_scan = 0.0

    def run(self) -> int:
        self._start_events()
        backend = "polling" if self._observer is None else "watchdog"
        print(f"[watch] watching {self.input_dir} ({backend}) every {self.interval:.1f}s. "
              "Existing and new files are converted. Ctrl-C to stop")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                if self.records.lost and self.in_place:
                    self._adopt_everything()
                while True:
                    if self._folder_is_there():
                        for path, stamp in self._ready():
                            self._convert(pool, path, stamp)
                    time.sleep(self.interval)
        except KeyboardInterrupt:
            print(f"\n[watch] stopped. Total processed: {self._processed}")
            return EXIT_CANCELLED
        finally:
            self._stop_events()
            self.records.close()

    # Folder and file events

    def _identity(self) -> tuple[int, int] | None:
        try:
            info = self.input_dir.stat()
        except OSError:
            return None
        return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None

    def _folder_is_there(self) -> bool:
        """Check the watched folder, and pick up again after it was deleted or replaced."""
        now = self._identity()
        if now is None:
            if self._folder_id is not None:
                print(f"[watch] {self.input_dir} is gone or can't be reached. Waiting for it to come back")
                self._folder_id = None
                self._stop_events()
            return False
        if self._folder_id is None:
            print(f"[watch] {self.input_dir} is back")
        elif now != self._folder_id:
            print(f"[watch] {self.input_dir} was replaced. Watching the new folder")
        elif self._observer is None or all(
            thread.is_alive() for thread in (self._observer, *getattr(self._observer, "emitters", ()))
        ):
            return True
        elif time.monotonic() - self._observer_started < 60:
            self._polling_only = True
            print("[watch] file events keep stopping. Listing the folder every round instead")
        else:
            print("[watch] file events stopped. Starting them again")
        if now != self._last_folder_id:
            self.records.forget_outputs()
        self._folder_id = self._last_folder_id = now
        self._failed.clear()
        self._start_events()
        return True

    def _start_events(self) -> None:
        self._stop_events()
        self._next_full_scan = 0.0
        if self._polling_only:
            return
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler
        except ImportError:
            return
        watch = self

        class Handler(FileSystemEventHandler):
            def on_created(self, event):
                watch._event(event.src_path, event.is_directory)

            def on_modified(self, event):
                if not event.is_directory:
                    watch._event(event.src_path, False)

            def on_deleted(self, event):
                if not event.is_directory:
                    watch._event(event.src_path, False)

            def on_moved(self, event):
                if not event.is_directory:
                    watch._event(event.src_path, False)
                watch._event(event.dest_path, event.is_directory)

        observer = Observer()
        try:
            observer.schedule(Handler(), str(self.input_dir), recursive=self.recursive)
            observer.start()
        except OSError as exc:
            self._polling_only = True
            print(f"[watch] file events aren't available for this folder ({exc}). "
                  "Listing it every round instead")
            return
        self._observer = observer
        self._observer_started = time.monotonic()

    def _stop_events(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            observer.join(timeout=2)

    def _event(self, name, is_directory: bool) -> None:
        if is_directory:
            self._next_full_scan = 0.0  # a folder arrives with its files already inside
            return
        path = Path(os.fsdecode(name))
        if path.suffix.lower() in self.supported and not self._is_output(path):
            self._look_again(path)

    def _look_again(self, path: Path) -> None:
        with self._lock:
            self._pending.add(path)

    def _is_output(self, path: Path) -> bool:
        return _is_temp_output(path) or (
            self._output_root is not None and _path_is_within(path, self._output_root)
        )

    # Finding files that are ready

    def _walk(self, folder: Path, visited: set[str]):
        try:
            real = str(folder.resolve(strict=False))
            if real in visited:
                return
            visited.add(real)
            entries = list(folder.iterdir())
        except OSError:
            return
        for path in entries:
            if self._is_output(path):
                continue
            try:
                if path.is_dir():
                    if self.recursive:
                        yield from self._walk(path, visited)
                elif path.suffix.lower() in self.supported and path.is_file():
                    yield path
            except OSError:
                continue

    def _adopt_everything(self) -> None:
        """Without the record there's no telling which photos were converted already."""
        found = list(self._walk(self.input_dir, set()))
        for path in found:
            self.records.adopt(path)
        print(f"[watch] the record of converted photos was damaged or unreadable. "
              f"{len(found)} files already in the folder are left alone, new ones are converted")

    def _candidates(self) -> list[Path]:
        with self._lock:
            found, self._pending = self._pending, set()
        if self._observer is None or time.monotonic() >= self._next_full_scan:
            self._next_full_scan = time.monotonic() + self.FULL_SCAN_SECONDS
            everything = list(self._walk(self.input_dir, set()))
            self.records.forget_missing(everything)
            found.update(everything)
        return sorted(found)

    def _ready(self) -> list[tuple[Path, tuple[int, int]]]:
        """Files that haven't changed since the last round and still need converting."""
        _prune_watch_state(self._settling, self._retry, self._failed, self._told)
        ready = []
        for path in self._candidates():
            stamp = _file_fingerprint(path)
            if stamp is None:
                self.records.forget(path)
                continue
            state = self.records.state(path, stamp)
            if state == "changed" and self._told.get(path) != stamp:
                self._told[path] = stamp
                print(f"[watch] SKIP {path.name}: it was converted here before and has changed since. "
                      "Save it under a new name to convert it again")
            if state or self._failed.get(path) == stamp:
                self._settling.pop(path, None)
                continue
            if self._settling.get(path) != stamp:
                self._settling[path] = stamp
                self._retry.pop(path, None)
                self._look_again(path)
            elif self._retry.get(path, (0, 0.0))[1] > time.monotonic():
                self._look_again(path)
            else:
                ready.append((path, stamp))
        return ready

    # Converting

    def _convert(self, pool, path: Path, stamp: tuple[int, int]) -> None:
        if _file_fingerprint(path) != stamp:  # changed while others were converted
            self._look_again(path)
            return
        if _being_written(path):
            self._try_later(path, stamp, "another program is still writing to it", errno.EACCES)
            return
        future = pool.submit(convert_file, path, self.output_dir,
                             seq=self._processed + 1, opts=self.opts)
        stopping = False
        while not future.done():
            try:
                wait_for_futures([future], timeout=0.2)
            except KeyboardInterrupt:
                if not stopping:
                    print(f"\n[watch] finishing {path.name}, then stopping")
                stopping = True
        try:
            result = future.result()
        except Exception as exc:
            result = ConvertResult(src=path, error=str(exc),
                                   error_code=exc.errno if isinstance(exc, OSError) else None)
        if result.success or result.skipped:
            self._finished(path, stamp, result)
        else:
            self._try_later(path, stamp, result.error, result.error_code)
        if stopping:
            raise KeyboardInterrupt

    def _finished(self, path: Path, stamp: tuple[int, int], result: "ConvertResult") -> None:
        attempt, _due = self._retry.pop(path, (0, 0.0))
        self._settling.pop(path, None)
        self._processed += 1
        if result.success:
            retried = f" (retry {attempt})" if attempt else ""
            print(f"[watch] OK  {path.name} -> {result.dst.name}{retried}{_source_note(result)}")
        else:
            print(f"[watch] SKIP {path.name}")
        for warning in result.warnings:
            print(f"[watch] WARN {path.name}: {warning}")
        try:
            self.records.remember(path, stamp, result)
        except OSError as exc:
            print(f"[watch] WARN {path.name}: {exc.strerror or exc}")
            self._failed[path] = stamp  # not again in this run

    def _try_later(self, path: Path, stamp: tuple[int, int], error: str, code: int | None) -> None:
        attempt, _due = self._retry.get(path, (0, 0.0))
        waits = code in _WATCH_WAIT_ERRORS or _watch_error_is_transient(code)
        if waits or attempt < self.MAX_RETRIES:
            delay = min(self.MAX_DELAY, self.interval * 2 ** min(attempt, 10))
            self._retry[path] = (attempt + 1, time.monotonic() + delay)
            count = f"{attempt + 1}" if waits else f"{attempt + 1}/{self.MAX_RETRIES}"
            print(f"[watch] FAIL {path.name}: {error} (retry {count} in {delay:.0f}s)")
            self._look_again(path)
        else:
            self._retry.pop(path, None)
            self._settling.pop(path, None)
            self._failed[path] = stamp
            print(f"[watch] FAIL {path.name}: {error} (trying again when the file changes)")


def _watch_directory(args, input_dir: Path, output_dir: Path,
                     resize_mode: str = "none", resize_value: int = 1920) -> int:
    """Watch one folder and convert what arrives. Returns an exit code after Ctrl-C."""
    return _FolderWatch(args, input_dir, output_dir, resize_mode, resize_value).run()


def _desktop_exec_arg(value: str) -> str:
    """Quote a freedesktop Exec argument; spaces in Python/script paths are common."""
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _normalize_shell_preset_name(preset_name: str | None) -> str | None:
    """Validate and normalize a preset name before embedding it in a shell command."""
    if preset_name is None:
        return None
    name = str(preset_name).strip()
    if not name or name == "(none)":
        return None
    if "\r" in name or "\n" in name:
        raise ValueError("preset name cannot contain line breaks")
    if load_preset(name) is None:
        raise ValueError(f"unknown preset: {name}")
    return name


def _app_command() -> list[str]:
    """What starts this app: the packaged program itself, or Python with this file."""
    if _is_frozen():
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve())]


def _shell_commands(preset_name: str | None = None) -> tuple[str, str]:
    """The commands a file manager runs for selected files and for a folder."""
    system = platform.system()
    if system == "Windows":
        quote, selection = (lambda value: f'"{value}"'), '"%1"'
    elif system == "Linux":
        quote, selection = _desktop_exec_arg, "%F"
    else:
        quote, selection = shlex.quote, '"$@"'
    command = " ".join(quote(part) for part in _app_command())
    if preset_name:
        value = subprocess.list2cmdline([preset_name]) if system == "Windows" else quote(preset_name)
        command += f" --preset {value}"
    command += " --show-errors"
    if system in ("Windows", "Linux"):
        command = command.replace("%", "%%")
    return f"{command} --files {selection}", f"{command} --input {selection}"


SHELL_MENU_PACKAGE = "ImgConverter.ShellMenu"
SHELL_MENU_FILES = ("ImgConverterMenu.dll", "ImgConverterMenu.msix", "ImgConverterMenu.cer")


def _shell_menu_source() -> Path | None:
    """The built Windows 11 menu (DLL, sparse package, certificate), if this copy has it."""
    if meipass := getattr(sys, "_MEIPASS", None):
        base = Path(meipass) / "shellmenu"
    else:
        base = Path(__file__).resolve().parent / "packaging" / "shellmenu" / "out"
    return base if all((base / name).is_file() for name in SHELL_MENU_FILES) else None


def _shell_menu_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "ImgConverter" / "shellmenu"


def _run_hidden(args: list[str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    return subprocess.run(
        args, capture_output=True, text=True, errors="replace", env=env, timeout=180,
        stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _powershell(command: str) -> subprocess.CompletedProcess:
    return _run_hidden(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "$ErrorActionPreference = 'Stop'; " + command])


def _ps_quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _windows_build() -> int:
    return sys.getwindowsversion().build if os.name == "nt" else 0


def _windows11_menu(uninstall: bool, files_command: str = "", folders_command: str = "") -> str:
    """Add or remove "Convert with ImgConverter" in the first level of the Windows 11 menu.

    A sparse package gives the bundled IExplorerCommand DLL the identity Explorer
    asks for. Windows installs it only when its certificate is in the machine's
    Trusted People store (the user's store isn't enough: 0x800B0109), so adding
    the certificate asks for elevation once. The key that signed it was thrown
    away when the app was built, so the certificate can't vouch for anything
    else. Returns what happened.
    """
    import hashlib

    target = _shell_menu_dir()
    remove = f"Get-AppxPackage -Name {SHELL_MENU_PACKAGE} | Remove-AppxPackage"
    certificate = target / "ImgConverterMenu.cer"
    if uninstall:
        done = _powershell(remove)
        if certificate.is_file():
            thumbprint = hashlib.sha1(certificate.read_bytes()).hexdigest()
            if _run_hidden(["certutil.exe", "-store", "TrustedPeople", thumbprint]).returncode == 0:
                _run_elevated("certutil.exe", f"-delstore TrustedPeople {thumbprint}")
        shutil.rmtree(target, ignore_errors=True)
        if done.returncode:
            raise OSError(_powershell_error(done))
        return "removed the Windows 11 menu entry"
    source = _shell_menu_source()
    if source is None:
        return ("the first-level Windows 11 menu comes with the packaged app; from source, "
                "run packaging/shellmenu/build_shellmenu.py first")
    target.mkdir(parents=True, exist_ok=True)
    for name in SHELL_MENU_FILES:
        new = (source / name).read_bytes()
        if not (target / name).is_file() or (target / name).read_bytes() != new:
            try:
                (target / name).write_bytes(new)
            except PermissionError as exc:
                raise OSError(f"{name} is in use by Explorer; sign out and back in, "
                              "then register again") from exc
    files_prefix = files_command.removesuffix(' "%1"').replace("%%", "%")
    folders_prefix = folders_command.removesuffix(' "%1"').replace("%%", "%")
    (target / "shellmenu.cfg").write_text(
        f"Title=Convert with ImgConverter\nIcon={_app_command()[0]},0\n"
        f"Files={files_prefix}\nFolder={folders_prefix}\n", encoding="utf-8")
    thumbprint = hashlib.sha1(certificate.read_bytes()).hexdigest()
    if _run_hidden(["certutil.exe", "-store", "TrustedPeople", thumbprint]).returncode:
        code = _run_elevated("certutil.exe", f'-addstore TrustedPeople "{certificate}"')
        if code:
            raise OSError("Windows didn't let ImgConverter trust its menu certificate"
                          + (" (the permission request was declined)" if code == 1223 else f" (code {code})"))
    done = _powershell(f"{remove}; Add-AppxPackage -Path {_ps_quote(target / SHELL_MENU_FILES[1])} "
                       f"-ExternalLocation {_ps_quote(target)}")
    if done.returncode:
        raise OSError(_powershell_error(done))
    return "added Convert with ImgConverter to the first level of the Windows 11 menu"


def _powershell_error(done: subprocess.CompletedProcess) -> str:
    lines = [line.strip() for line in (done.stderr or done.stdout or "").splitlines() if line.strip()]
    for line in lines:
        if line.lower().startswith("error 0x"):
            return line
    return lines[0] if lines else f"PowerShell exited with {done.returncode}"


def _run_elevated(program: str, parameters: str) -> int:
    """Run a program as administrator, hidden, and wait. Returns its exit code (1223: declined)."""
    import ctypes
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
        ]

    info = ShellExecuteInfo(cbSize=ctypes.sizeof(ShellExecuteInfo), fMask=0x40 | 0x400,  # wait, no UI
                            lpVerb="runas", lpFile=program, lpParameters=parameters, nShow=0)
    if not ctypes.WinDLL("shell32", use_last_error=True).ShellExecuteExW(ctypes.byref(info)):
        return ctypes.get_last_error() or 1
    kernel32 = ctypes.windll.kernel32
    kernel32.WaitForSingleObject(info.hProcess, 120_000)
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    kernel32.CloseHandle(info.hProcess)
    return code.value


def _install_shell_integration(
    uninstall: bool = False,
    *,
    preset_name: str | None = None,
    notes: list | None = None,
) -> int:
    """Install / uninstall OS-level shell integration.

    Windows : adds 'Convert with ImgConverter' to the Explorer right-click menu
              for image files via the image-scoped SystemFileAssociations key.
    macOS   : prints the Automator Quick Action recipe (manual; safer than
              auto-installing into ~/Library/Services).
    Linux   : writes ~/.local/share/applications/imgconverter.desktop +
              ~/.local/share/file-manager/actions/imgconverter.desktop.
    """
    system = platform.system()
    try:
        preset_name = _normalize_shell_preset_name(preset_name)
    except ValueError as exc:
        print(f"[shell-integration] failed: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    files_command, folders_command = _shell_commands(preset_name)

    if system == "Windows":
        try:
            import winreg
        except ImportError:
            print("[shell-integration] winreg unavailable.", file=sys.stderr)
            return EXIT_DEP_MISSING
        root = winreg.HKEY_CURRENT_USER
        file_base = r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter"
        legacy_file_base = r"Software\Classes\*\shell\ImgConverter"
        file_cmd_key = file_base + r"\command"
        dir_base = r"Software\Classes\Directory\shell\ImgConverter"
        dir_cmd_key = dir_base + r"\command"
        if uninstall:
            failures = []
            registry_trees = [
                (file_cmd_key, file_base),
                (legacy_file_base + r"\command", legacy_file_base),
                (dir_cmd_key, dir_base),
            ]
            for cmd_key, base in registry_trees:
                try:
                    winreg.DeleteKey(root, cmd_key)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failures.append(f"{cmd_key}: {exc}")
                try:
                    winreg.DeleteKey(root, base)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failures.append(f"{base}: {exc}")
            if _windows_build() >= 22000:
                try:
                    print(f"[shell-integration] {_windows11_menu(True)}")
                except (OSError, subprocess.SubprocessError) as exc:
                    failures.append(f"Windows 11 menu: {exc}")
                    if notes is not None:
                        notes.append(f"Windows 11 menu: {exc}")
            if failures:
                print(
                    f"[shell-integration] removal failed: {'; '.join(failures)}",
                    file=sys.stderr,
                )
                return EXIT_INPUT_ERROR
            print("[shell-integration] removed.")
            return EXIT_OK
        try:
            with winreg.CreateKeyEx(root, file_base, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "Convert with ImgConverter")
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, sys.executable)
                winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
            with winreg.CreateKeyEx(root, file_cmd_key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, files_command)
            with winreg.CreateKeyEx(root, dir_base, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "Convert folder with ImgConverter")
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, sys.executable)
            with winreg.CreateKeyEx(root, dir_cmd_key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, folders_command)
            print(f"[shell-integration] installed: HKCU\\{file_base} and HKCU\\{dir_base}")
            if _windows_build() >= 22000:
                try:
                    print(f"[shell-integration] {_windows11_menu(False, files_command, folders_command)}")
                except (OSError, subprocess.SubprocessError) as exc:
                    warning = (f"The first-level Windows 11 menu wasn't added ({exc}); "
                               "the entry is under Show more options.")
                    print(f"[shell-integration] warning: {warning}", file=sys.stderr)
                    if notes is not None:
                        notes.append(warning)
            return EXIT_OK
        except OSError as e:
            print(f"[shell-integration] failed: {e}", file=sys.stderr)
            return EXIT_INPUT_ERROR

    if system == "Linux":
        share = Path.home() / ".local" / "share"
        apps_dir = share / "applications"
        actions_dir = share / "file-manager" / "actions"
        if uninstall:
            failures = []
            for p in (apps_dir / "imgconverter.desktop",
                       actions_dir / "imgconverter.desktop"):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    failures.append(f"{p}: {exc}")
            if failures:
                print(
                    f"[shell-integration] removal failed: {'; '.join(failures)}",
                    file=sys.stderr,
                )
                return EXIT_INPUT_ERROR
            print("[shell-integration] removed.")
            return EXIT_OK
        try:
            apps_dir.mkdir(parents=True, exist_ok=True)
            actions_dir.mkdir(parents=True, exist_ok=True)
            desktop_content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Convert with ImgConverter\n"
                f"Exec={files_command}\n"
                "MimeType=image/heic;image/heif;image/avif;image/jpeg;image/png;image/webp;image/tiff;\n"
                "Terminal=false\n"
                "Categories=Graphics;\n"
            )
            _write_text_atomic(apps_dir / "imgconverter.desktop", desktop_content)
            _write_text_atomic(actions_dir / "imgconverter.desktop", desktop_content)
        except OSError as exc:
            print(f"[shell-integration] failed: {exc}", file=sys.stderr)
            return EXIT_INPUT_ERROR
        print(f"[shell-integration] installed at {apps_dir / 'imgconverter.desktop'}")
        return EXIT_OK

    if system == "Darwin":
        print(
            "[shell-integration] macOS install:\n"
            "  1. Open Automator -> New -> Quick Action\n"
            "  2. Workflow receives: image files in Finder\n"
            "  3. Add 'Run Shell Script' action:\n"
            f"      {files_command}\n"
            "  4. Save as 'Convert with ImgConverter'\n"
            "  Auto-install into ~/Library/Services is intentionally skipped\n"
            "  because Automator workflows are signed bundles."
        )
        return EXIT_OK

    print(f"[shell-integration] no built-in installer for {system}.", file=sys.stderr)
    return EXIT_INPUT_ERROR


def _parse_canvas(spec: str | None) -> tuple[int, int] | None:
    """Parse 'WxH' into (W, H) ints; None on bad or non-positive input."""
    if not spec or not spec.strip():
        return None
    try:
        w, h = spec.lower().split("x")
        w, h = int(w), int(h)
        if w <= 0 or h <= 0:
            return None
        return (w, h)
    except (ValueError, AttributeError):
        return None


def _build_convert_options(args, *, resize_mode: str = "none",
                           resize_value: int = 1920,
                           input_dir: Path | None = None) -> ConvertOptions:
    """Build a ConvertOptions from an argparse Namespace."""
    _sf: set[str] = set()
    if getattr(args, "strip_metadata", False):
        _sf.add("all")
    if getattr(args, "strip_gps", False):
        _sf.add("gps")
    if getattr(args, "strip_device", False):
        _sf.add("device")

    # Editing layer: adjustment preset provides a base; explicit numeric flags
    # stack additively, boolean toggles OR together. --social maps to a canvas.
    _preset_edits = ADJUST_PRESETS.get(getattr(args, "adjust_preset", None) or "", {})

    def _edit_num(field: str, lo: int, hi: int) -> int:
        base = int(_preset_edits.get(field, 0) or 0)
        val = getattr(args, field, None)
        total = base + (int(val) if val is not None else 0)
        return max(lo, min(hi, total))

    def _edit_bool(field: str) -> bool:
        return bool(_preset_edits.get(field, False)) or bool(getattr(args, field, False))

    _blur = getattr(args, "blur", None)
    _blur = max(0.0, min(20.0, float(_blur))) if _blur is not None else 0.0
    _tint = getattr(args, "tint", None) or _preset_edits.get("tint")
    _border = getattr(args, "border", None) or 0

    _canvas = _parse_canvas(getattr(args, "canvas", None))
    _social = getattr(args, "social", None)
    if _social and _canvas is None:
        _canvas = SOCIAL_PRESETS.get(_social)

    return ConvertOptions(
        fmt=args.format,
        jpeg_quality=args.quality,
        preserve_metadata=not getattr(args, "strip_metadata", False),
        preserve_structure=not getattr(args, "no_structure", False),
        base_dir=input_dir,
        in_place=getattr(args, "in_place", False),
        skip_existing=getattr(args, "skip_existing", False),
        resize_mode=resize_mode,
        resize_value=resize_value,
        prefix=getattr(args, "prefix", ""),
        suffix=getattr(args, "suffix", ""),
        lossless_webp=getattr(args, "lossless", False),
        progressive_jpeg=getattr(args, "progressive", False),
        jpegli=getattr(args, "jpegli", False),
        chroma_subsampling=getattr(args, "chroma_420", False),
        convert_to_srgb=getattr(args, "srgb", False),
        tiff_compression=getattr(args, "tiff_compression", "none"),
        png_compress_level=getattr(args, "png_level", 6),
        use_exiftool=not getattr(args, "no_exiftool", False),
        keep_dates=not getattr(args, "no_keep_dates", False),
        name_template=getattr(args, "template", None),
        only_if_smaller_pct=getattr(args, "only_if_smaller", None),
        dpi=(args.dpi, args.dpi) if getattr(args, "dpi", None) else None,
        icc_override=getattr(args, "icc", None),
        emit_xmp_sidecar=getattr(args, "xmp_sidecar", False),
        recompress_lossless=getattr(args, "recompress", False),
        quality_mode=_build_quality_mode(args),
        watermark=getattr(args, "watermark", None),
        canvas=_canvas,
        canvas_bg=getattr(args, "canvas_bg", "transparent"),
        background=getattr(args, "background", "white"),
        tone_map=getattr(args, "tone_map", "none"),
        avif_speed=getattr(args, "avif_speed", 6),
        avif_codec=getattr(args, "avif_codec", "auto"),
        png_lossy=getattr(args, "png_lossy", False),
            backend=getattr(args, "backend", "pillow"),
        cpu_priority=getattr(args, "cpu_priority", "normal"),
        max_pixels=int(getattr(args, "max_pixels", DEFAULT_MAX_PIXELS)),
        max_decoded_bytes=(
            _parse_size_spec(getattr(args, "max_decoded_bytes", "512MB"))
            or DEFAULT_MAX_DECODED_BYTES
        ),
        max_frames=int(getattr(args, "max_frames", DEFAULT_MAX_FRAMES)),
        max_decode_seconds=float(
            getattr(args, "max_decode_seconds", DEFAULT_MAX_DECODE_SECONDS)
        ),
        render_dpi=float(getattr(args, "render_dpi", 0.0) or 0.0),
        strip_fields=frozenset(_sf),
        brightness=_edit_num("brightness", -100, 100),
        contrast=_edit_num("contrast", -100, 100),
        saturation=_edit_num("saturation", -100, 100),
        sharpness=_edit_num("sharpness", 0, 100),
        blur=_blur,
        hue=_edit_num("hue", 0, 360),
        grayscale=_edit_bool("grayscale"),
        sepia=_edit_bool("sepia"),
        invert=_edit_bool("invert"),
        vignette=_edit_num("vignette", 0, 100),
        grain=_edit_num("grain", 0, 100),
        tint=_tint,
        border_width=max(0, int(_border)),
        border_color=getattr(args, "border_color", "#ffffff"),
    )


def _build_quality_mode(args) -> tuple[str, float] | None:
    """Translate --target-kb / --target-psnr / --target-ssimulacra2 into the (mode, target) tuple."""
    if getattr(args, "target_kb", None) is not None:
        return ("target-kb", float(args.target_kb))
    if getattr(args, "target_psnr", None) is not None:
        return ("target-psnr", float(args.target_psnr))
    if getattr(args, "target_ssimulacra2", None) is not None:
        return ("target-ssimulacra2", float(args.target_ssimulacra2))
    return None


def _validate_cli_args(args) -> list[str]:
    """Return user-facing validation errors for argparse values."""
    errors: list[str] = []
    if getattr(args, "stdin_null", False) and not getattr(args, "stdin_files", False):
        errors.append("--stdin-null requires --stdin-files")
    if getattr(args, "in_place", False) and getattr(args, "output", None):
        errors.append("--in-place cannot be combined with --output")
    if getattr(args, "in_place", False) and getattr(args, "proof", None) is not None:
        errors.append("--proof cannot be combined with --in-place; a trial run never touches the originals")
    if getattr(args, "watch", False):
        watch_conflicts = (
            ("dry_run", "--dry-run"),
            ("proof", "--proof"),
            ("report", "--report"),
            ("progress", "--progress"),
            ("use_cache", "--use-cache"),
            ("resume", "--resume"),
            ("dedup_warn", "--dedup-warn"),
            ("dedup_skip", "--dedup-skip"),
            ("max_memory", "--max-memory"),
        )
        for attr, flag in watch_conflicts:
            if getattr(args, attr, None):
                errors.append(f"{flag} cannot be combined with --watch")
        if getattr(args, "when_done", "nothing") != "nothing":
            errors.append("--when-done cannot be combined with --watch")
        if getattr(args, "frames", "first") != "first":
            errors.append("--frames cannot be combined with --watch")
    if getattr(args, "workers", 1) < 1 or getattr(args, "workers", 1) > 32:
        errors.append("--workers must be between 1 and 32")
    if getattr(args, "proof", None) is not None and args.proof < 1:
        errors.append("--proof must be at least 1")
    if getattr(args, "use_processes", False) and (PLUGIN_DECODERS or PLUGIN_ENCODERS or PLUGIN_STORAGE):
        errors.append("--use-processes is incompatible with loaded plugins; use thread workers")
    if getattr(args, "quality", 92) < 50 or getattr(args, "quality", 92) > 100:
        errors.append("--quality must be between 50 and 100")
    if getattr(args, "png_level", 6) < 1 or getattr(args, "png_level", 6) > 9:
        errors.append("--png-level must be between 1 and 9")
    if getattr(args, "avif_speed", 6) < 0 or getattr(args, "avif_speed", 6) > 10:
        errors.append("--avif-speed must be between 0 and 10")
    if getattr(args, "target_kb", None) is not None and args.target_kb <= 0:
        errors.append("--target-kb must be greater than 0")
    if getattr(args, "target_psnr", None) is not None and args.target_psnr <= 0:
        errors.append("--target-psnr must be greater than 0")
    if getattr(args, "target_ssimulacra2", None) is not None and args.target_ssimulacra2 <= 0:
        errors.append("--target-ssimulacra2 must be greater than 0")
    quality_targets = sum(1 for a in ("target_kb", "target_psnr", "target_ssimulacra2")
                         if getattr(args, a, None) is not None)
    if quality_targets > 1:
        errors.append("--target-kb, --target-psnr, and --target-ssimulacra2 are mutually exclusive")
    if getattr(args, "only_if_smaller", None) is not None:
        if args.only_if_smaller <= 0 or args.only_if_smaller >= 100:
            errors.append("--only-if-smaller must be greater than 0 and less than 100")
    if getattr(args, "dpi", None) is not None and args.dpi <= 0:
        errors.append("--dpi must be greater than 0")
    if getattr(args, "resize", None):
        parts = str(args.resize).split(":")
        if len(parts) != 2 or parts[0] not in {"max_dim", "scale"}:
            errors.append("--resize must be max_dim:VALUE or scale:VALUE")
        else:
            try:
                if int(parts[1]) <= 0:
                    errors.append("--resize value must be greater than 0")
            except ValueError:
                errors.append("--resize value must be an integer")
    for flag_name, attr in (("--prefix", "prefix"), ("--suffix", "suffix")):
        val = getattr(args, attr, "") or ""
        if any(c in val for c in ("/", "\\", "..")):
            errors.append(f"{flag_name} must not contain path separators or '..'")
    if getattr(args, "canvas", None) and _parse_canvas(args.canvas) is None:
        errors.append("--canvas must be WIDTHxHEIGHT with positive integers")
    try:
        _parse_color(getattr(args, "canvas_bg", None) or "transparent")
    except ValueError:
        errors.append("--canvas-bg must be 'transparent', '#RRGGBB', '#RRGGBBAA' or a named color")
    try:
        _solid_color(getattr(args, "background", None) or "white")
    except ValueError:
        errors.append("--background must be '#RRGGBB' or a named color")
    # Editing-layer ranges (None = flag not supplied).
    for _flag, _attr, _lo, _hi in (
        ("--brightness", "brightness", -100, 100),
        ("--contrast", "contrast", -100, 100),
        ("--saturation", "saturation", -100, 100),
        ("--sharpness", "sharpness", 0, 100),
        ("--hue", "hue", 0, 360),
        ("--vignette", "vignette", 0, 100),
        ("--grain", "grain", 0, 100),
    ):
        _v = getattr(args, _attr, None)
        if _v is not None and (_v < _lo or _v > _hi):
            errors.append(f"{_flag} must be between {_lo} and {_hi}")
    _blur = getattr(args, "blur", None)
    if _blur is not None and (_blur < 0 or _blur > 20):
        errors.append("--blur must be between 0 and 20")
    _border = getattr(args, "border", None)
    if _border is not None and _border < 0:
        errors.append("--border must be 0 or greater")
    if getattr(args, "tint", None) and _parse_hex_rgb(str(args.tint).split("@")[0], None) is None:
        errors.append("--tint colour must be '#RRGGBB' or a named colour, optionally '@STRENGTH'")
    if getattr(args, "max_file_size", None):
        if _parse_size_spec(args.max_file_size) is None:
            errors.append("--max-file-size must be a size like 500MB, 2GB, or 100KB")
    max_pixels = getattr(args, "max_pixels", DEFAULT_MAX_PIXELS)
    if max_pixels <= 0:
        errors.append("--max-pixels must be greater than 0")
    max_decoded_bytes = _parse_size_spec(
        getattr(args, "max_decoded_bytes", "512MB") or ""
    )
    if max_decoded_bytes is None or max_decoded_bytes <= 0:
        errors.append("--max-decoded-bytes must be a positive size like 512MB or 2GB")
    max_frames = getattr(args, "max_frames", DEFAULT_MAX_FRAMES)
    if max_frames <= 0:
        errors.append("--max-frames must be greater than 0")
    max_decode_seconds = getattr(
        args, "max_decode_seconds", DEFAULT_MAX_DECODE_SECONDS,
    )
    if not math.isfinite(max_decode_seconds) or max_decode_seconds < 0:
        errors.append("--max-decode-seconds must be 0 or greater")
    render_dpi = getattr(args, "render_dpi", 0.0) or 0.0
    if not math.isfinite(render_dpi) or not 0 <= render_dpi <= MAX_RENDER_DPI:
        errors.append(f"--render-dpi must be between 0 and {MAX_RENDER_DPI}")
    if getattr(args, "backend", "pillow") == "vips":
        if getattr(args, "format", "auto") == "auto":
            errors.append("--backend vips requires an explicit --format")
        if not getattr(args, "strip_metadata", False):
            errors.append("--backend vips does not preserve metadata; add --strip-metadata to acknowledge")
        unsupported = []
        if getattr(args, "resize", None):
            unsupported.append("--resize")
        if getattr(args, "watermark", None):
            unsupported.append("--watermark")
        if getattr(args, "canvas", None):
            unsupported.append("--canvas")
        if getattr(args, "tone_map", "none") != "none":
            unsupported.append("--tone-map")
        if getattr(args, "dpi", None):
            unsupported.append("--dpi")
        if getattr(args, "icc", None):
            unsupported.append("--icc")
        if getattr(args, "xmp_sidecar", False):
            unsupported.append("--xmp-sidecar")
        if getattr(args, "recompress", False):
            unsupported.append("--recompress")
        if getattr(args, "target_kb", None) is not None:
            unsupported.append("--target-kb")
        if getattr(args, "target_psnr", None) is not None:
            unsupported.append("--target-psnr")
        if getattr(args, "target_ssimulacra2", None) is not None:
            unsupported.append("--target-ssimulacra2")
        if getattr(args, "png_lossy", False):
            unsupported.append("--png-lossy")
        for _ef in ("brightness", "contrast", "saturation", "sharpness", "blur",
                    "hue", "vignette", "grain", "tint", "border", "social"):
            if getattr(args, _ef, None):
                unsupported.append("--" + _ef.replace("_", "-"))
        for _ef in ("grayscale", "sepia", "invert"):
            if getattr(args, _ef, False):
                unsupported.append("--" + _ef)
        if getattr(args, "adjust_preset", None):
            unsupported.append("--adjust-preset")
        if unsupported:
            errors.append("--backend vips does not support: " + ", ".join(unsupported))
    return errors


def _common_parent_for_paths(paths: list[Path]) -> Path:
    """Find a shared parent, falling back safely for multi-root selections."""
    if not paths:
        return Path.cwd().resolve()
    try:
        return Path(os.path.commonpath([str(path) for path in paths])).resolve()
    except (ValueError, OSError):
        try:
            return paths[0].resolve()
        except OSError:
            return paths[0]


def _collect_cli_input_refs(args) -> tuple[Path, list[Path], list[Path]]:
    """Resolve CLI file/directory selections into a common base, dirs, and files."""
    refs: list[Path] = []
    if getattr(args, "input", None):
        refs.append(Path(args.input).expanduser().resolve())
    refs.extend(Path(p).expanduser().resolve() for p in (getattr(args, "files", None) or []))

    if getattr(args, "stdin_files", False):
        if refs:
            print("[ERROR] --stdin-files is mutually exclusive with --input and --files.",
                  file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        raw = stream.read()
        text = raw.decode("utf-8", errors="surrogateescape") if isinstance(raw, bytes) else str(raw)
        if getattr(args, "stdin_null", False):
            values = (value for value in text.split("\0") if value)
        else:
            values = (
                line[:-1] if line.endswith("\r") else line
                for line in text.split("\n")
                if line.rstrip("\r")
            )
        for value in values:
            refs.append(Path(value).expanduser().resolve())

    if not refs:
        print("[ERROR] Provide --input, --files, or --stdin-files.", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    dirs: list[Path] = []
    files: list[Path] = []
    missing: list[Path] = []
    for ref in refs:
        if ref.is_dir():
            dirs.append(ref)
        elif ref.is_file():
            files.append(ref)
        else:
            missing.append(ref)
    if missing:
        print(f"[ERROR] Path not found: {missing[0]}", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    common_inputs = dirs + [f.parent for f in files]
    base_dir = _common_parent_for_paths(common_inputs)
    return base_dir, dirs, files


def _scan_cli_inputs(
    args,
    base_dir: Path,
    input_dirs: list[Path],
    input_files: list[Path],
    max_bytes: int | None,
    output_dir: Path | None = None,
) -> ScanResult:
    """Scan selected CLI directories and files into a single ScanResult."""
    t0 = time.perf_counter()
    supported = get_supported_extensions()
    scan = ScanResult()
    seen: set[str] = set()
    exclude_patterns = getattr(args, "exclude", None) or []
    output_root = Path(output_dir).resolve(strict=False) if output_dir else None
    excluded_output = (
        output_root
        if output_root and any(_path_is_within(output_root, directory) for directory in input_dirs)
        else None
    )

    missing = _missing_decoders()

    def _add_file(path: Path):
        if path.suffix.lower() not in supported:
            if hint := missing.get(path.suffix.lower()):
                scan.missing[hint] = scan.missing.get(hint, 0) + 1
            return
        if excluded_output and _path_is_within(path, excluded_output):
            return
        try:
            rel = path.relative_to(base_dir)
        except ValueError:
            rel = Path(path.name)
        if _path_matches_exclude(rel, exclude_patterns):
            return
        try:
            st = path.stat()
        except OSError:
            return
        if max_bytes is not None and st.st_size > max_bytes:
            return
        try:
            key = str(path.resolve(strict=False))
        except OSError:
            key = str(path)
        if key in seen:
            return
        seen.add(key)
        scan.files.append(path)
        scan.total_size += st.st_size

    for directory in input_dirs:
        sub = scan_directory(
            directory,
            recursive=args.recursive,
            exclude_patterns=exclude_patterns,
            max_file_size=max_bytes,
            exclude_roots=[excluded_output] if excluded_output else None,
        )
        for path in sub.files:
            _add_file(path)
        for hint, number in sub.missing.items():
            scan.missing[hint] = scan.missing.get(hint, 0) + number
    for path in input_files:
        _add_file(path)

    scan.files.sort()
    scan.elapsed = time.perf_counter() - t0
    return scan


def _execute_when_done(action: str):
    if action == "nothing" or not action:
        return
    if action == "close":
        sys.exit(EXIT_OK)
    if action == "sleep":
        if platform.system() == "Windows":
            _run_tool(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        elif platform.system() == "Darwin":
            _run_tool(["pmset", "sleepnow"])
        else:
            _run_tool(["systemctl", "suspend"])
    elif action == "shutdown":
        if platform.system() == "Windows":
            _run_tool(["shutdown", "/s", "/t", "60", "/c",
                       "ImgConverter: shutting down after batch conversion. "
                       "Run 'shutdown /a' to cancel."])
        elif platform.system() == "Darwin":
            _run_tool(["osascript", "-e",
                       'tell application "System Events" to shut down'])
        else:
            _run_tool(["systemctl", "poweroff"])


DedupUnavailableError = _dedup.DedupUnavailableError
_dedup_groups = _dedup.group_duplicates


def _picture_for_hashing(path: Path) -> Image.Image:
    with _open_picture(path) as img:
        return _reduce_depth(img).convert("RGB")


def _dedup_scan(
    files: list[Path],
    threshold: int = 8,
    cancel_check=None,
    progress=None,
) -> list[tuple[Path, Path, int]]:
    """Find near-duplicate image pairs. Raises DedupUnavailableError without imagehash."""
    return _dedup.find_duplicates(
        files, _picture_for_hashing, threshold=threshold,
        cancel_check=cancel_check, progress=progress)


class _DedupWorker(QThread):
    progress = pyqtSignal(int, int)
    finished_scan = pyqtSignal(object, str, bool)  # pairs, error, cancelled

    def __init__(self, files: list[Path], threshold: int = 8):
        super().__init__()
        self._files = list(files)
        self._threshold = threshold
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()
        self.requestInterruption()

    def run(self):
        try:
            dupes = _dedup_scan(
                self._files,
                threshold=self._threshold,
                cancel_check=self._stop_event.is_set,
                progress=self.progress.emit,
            )
            self.finished_scan.emit(dupes, "", self._stop_event.is_set())
        except Exception as exc:
            self.finished_scan.emit([], str(exc), self._stop_event.is_set())


def _get_free_memory_pct() -> float | None:
    """Return percentage of free system memory, or None if unavailable."""
    try:
        import psutil
        return psutil.virtual_memory().available / psutil.virtual_memory().total * 100
    except ImportError:
        pass
    if platform.system() == "Windows":
        try:
            kernel32 = ctypes.windll.kernel32
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return stat.ullAvailPhys / stat.ullTotalPhys * 100
        except Exception:
            pass
    elif platform.system() == "Linux":
        try:
            with open("/proc/meminfo") as f:
                info = {}
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        info[parts[0].strip()] = int(parts[1].strip().split()[0])
                total = info.get("MemTotal", 0)
                avail = info.get("MemAvailable", 0)
                if total > 0:
                    return avail / total * 100
        except Exception:
            pass
    return None


def _emit_progress(event: str, data: dict | None = None, *, enabled: bool = False):
    if not enabled:
        return
    payload = {"event": event}
    if data:
        payload.update(data)
    print(json.dumps(payload, default=str), file=sys.stderr, flush=True)


def _configure_cli_streams() -> None:
    """Use UTF-8 with replacement for redirected CLI output on Windows."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _run_cli(args):
    """Run headless CLI conversion."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    _configure_cli_streams()
    _diag_log(f"CLI invocation: format={args.format} input={args.input}")

    # Apply preset overlay (called before other arg-driven branches).
    if getattr(args, "preset", None):
        preset = load_preset(args.preset)
        if preset is None:
            available = ", ".join(list_presets().keys())
            print(f"[ERROR] Unknown preset: {args.preset!r}. Available: {available}",
                  file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)
        _apply_preset_to_args(args, preset)
        print(f"[preset] applied: {args.preset}")
    args.format = str(args.format).lower()

    validation_errors = _validate_cli_args(args)
    if validation_errors:
        for error in validation_errors:
            print(f"[ERROR] {error}", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    try:
        _configure_heif_security_limit(int(args.max_pixels))
    except Exception as exc:
        print(f"[WARN] Could not configure HEIF pixel limit: {exc}", file=sys.stderr)

    input_dir, input_dirs, input_files = _collect_cli_input_refs(args)

    if args.in_place:
        output_dir = input_dir
    elif args.output:
        output_dir = Path(args.output).expanduser().resolve()
    else:
        output_dir = input_dir / "converted"
    if not args.in_place and input_dirs == [output_dir] and not input_files:
        print("[ERROR] The output folder is the input folder, so every photo in it would count as "
              "output. Choose another --output, or use --in-place.", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    codec = getattr(args, "avif_codec", "auto")
    if args.format == "avif" and codec != "auto" and codec not in _avif_encoders():
        print(f"[ERROR] --avif-codec {codec}: this Pillow build has no {codec} encoder "
              f"(it has: {', '.join(_avif_encoders()) or 'none'}). Use --avif-codec auto.",
              file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)
    print(f"ImgConverter v{APP_VERSION} (CLI mode)")
    _log_dep_versions_cli()
    if getattr(args, "backend", "pillow") == "vips":
        if not HAS_VIPS:
            print("[ERROR] --backend vips requires pyvips. Run: pip install pyvips",
                  file=sys.stderr)
            sys.exit(EXIT_DEP_MISSING)
        print("[backend] WARNING: --backend vips is experimental. Metadata, resize,\n"
              "  watermark, canvas, tone-map, ICC override, and ExifTool passes are\n"
              "  not yet implemented — output will be quality-only conversion.",
              file=sys.stderr)
    if len(input_dirs) == 1 and not input_files:
        print(f"Input:  {input_dirs[0]}")
    else:
        print(f"Input:  {len(input_dirs) + len(input_files)} selected path(s)")
        print(f"Base:   {input_dir}")
    print(f"Output: {output_dir}")
    print(f"Format: {args.format}  Quality: {args.quality}  Workers: {args.workers}")
    flags = []
    if args.skip_existing: flags.append("skip-existing")
    if args.progressive: flags.append("progressive")
    if args.jpegli: flags.append("jpegli")
    if args.chroma_420: flags.append("chroma-4:2:0")
    if args.lossless: flags.append("lossless")
    if args.srgb: flags.append("sRGB")
    if args.no_structure: flags.append("flatten")
    if args.tiff_compression != "none": flags.append(f"tiff-{args.tiff_compression}")
    if args.png_level != 6: flags.append(f"png-level:{args.png_level}")
    if flags:
        print(f"Options: {', '.join(flags)}")
    if args.prefix:
        print(f"Prefix: '{args.prefix}'")
    if args.suffix:
        print(f"Suffix: '{args.suffix}'")

    # Validate JXL dependency
    if args.format == "jxl" and not HAS_JXL:
        print("[ERROR] JPEG XL output requires pillow-jxl-plugin (pip install pillow-jxl-plugin)",
              file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)

    # Validate AVIF dependency (Pillow 11.3+ native, was pillow-heif before v1.0)
    if args.format == "avif" and not HAS_AVIF:
        print("[ERROR] AVIF output requires Pillow >=11.3 with native AVIF support. "
              "Run: imgconverter --install-deps", file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)

    if args.format == "htj2k" and _htj2k_codec() is None:
        print(f"[ERROR] {HTJ2K_MISSING}", file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)

    built_in_formats = set(FORMAT_CHOICES)
    if args.format not in built_in_formats and args.format not in PLUGIN_ENCODERS:
        print(f"[ERROR] Unsupported output format: {args.format}", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    # Validate PNG compression level
    if args.png_level < 1 or args.png_level > 9:
        print(f"[ERROR] PNG compression level must be 1-9, got {args.png_level}",
              file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    # Parse resize
    resize_mode = "none"
    resize_value = 1920
    if args.resize:
        try:
            parts = args.resize.split(":")
            if len(parts) == 2 and parts[0] == "max_dim":
                resize_mode = "max_dim"
                resize_value = int(parts[1])
            elif len(parts) == 2 and parts[0] == "scale":
                resize_mode = "scale"
                resize_value = int(parts[1])
            else:
                print(f"[ERROR] Invalid resize format: {args.resize} (use max_dim:VALUE or scale:VALUE)",
                      file=sys.stderr)
                sys.exit(EXIT_INPUT_ERROR)
        except ValueError:
            print(f"[ERROR] Invalid resize value: {args.resize}", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)

    # Watch mode short-circuits the scan/convert pipeline.
    if getattr(args, "watch", False):
        if len(input_dirs) != 1 or input_files:
            print("[ERROR] --watch requires exactly one input directory.", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)
        sys.exit(_watch_directory(args, input_dir, output_dir, resize_mode, resize_value))

    memory_sampler = _start_optional_memory_sample(bool(getattr(args, "report", None)))

    # Memory pressure threshold
    _mem_threshold = getattr(args, "max_memory", None)
    if _mem_threshold is not None:
        _mem_threshold = max(1, min(99, int(_mem_threshold)))
        print(f"[memory] warning threshold: {_mem_threshold}% free")

    # Scan
    _progress_on = getattr(args, "progress", False)
    print(f"\nScanning{' recursively' if args.recursive else ''}...")
    _emit_progress("scan_start", {"input": str(input_dir)}, enabled=_progress_on)
    max_bytes = _parse_size_spec(getattr(args, "max_file_size", None) or "")
    if max_bytes:
        print(f"[filter] skipping files larger than {_fmt_size(max_bytes)}")
    # In place there's no output folder to leave out: it's the input folder itself.
    scan = _scan_cli_inputs(args, input_dir, input_dirs, input_files, max_bytes,
                            None if args.in_place else output_dir)
    found_files = bool(scan.files)
    print(f"Found {len(scan.files)} files ({_fmt_size(scan.total_size)}) in {scan.elapsed:.2f}s")
    if scan.missing:
        print(f"[skip] {_missing_note(scan.missing)}")
    _emit_progress("scan_done", {"count": len(scan.files), "total_bytes": scan.total_size,
                                  "elapsed": round(scan.elapsed, 3)}, enabled=_progress_on)

    recipe_hash = _cli_recipe_hash(args, output_dir, resize_mode, resize_value)
    resume_path = None
    # --resume: drop files that the previous run already converted.
    if getattr(args, "resume", False):
        resume_path = next((
            path for path in _batch_journals()
            if _journal_resume_matches(
                _load_batch_journal(path, start_only=True), input_dir, output_dir, recipe_hash,
            ) and not _journal_in_use(path)
        ), None)
        resume_journal = _load_batch_journal(resume_path) if resume_path else None
        if resume_journal:
            pre = len(scan.files)
            scan.files, ambiguous = _journal_resume_filter(
                resume_journal, scan.files, output_dir,
            )
            scan.total_size = sum(_size_or_zero(f) for f in scan.files)
            print(
                f"[resume] journal validated {pre - len(scan.files)} completed file(s); "
                f"continuing with {len(scan.files)}"
            )
            if ambiguous:
                print(
                    f"[resume] retrying {len(ambiguous)} file(s) left in an incomplete "
                    "conversion state"
                )
        else:
            state = _load_queue_state()
            if state and state.get("version") not in (None, APP_VERSION):
                print(
                    f"[resume] WARNING: queue was written by ImgConverter v{state.get('version')}; "
                    f"current version is v{APP_VERSION}"
                )
            resume_matches = bool(
                state
                and state.get("input") == str(input_dir)
                and state.get("output") == str(output_dir)
                and state.get("format") == args.format
                and state.get("quality") == args.quality
            )
            if resume_matches:
                done_set = set(state.get("done", []))
                pre = len(scan.files)
                scan.files = [f for f in scan.files if str(f) not in done_set]
                scan.total_size = sum(_size_or_zero(f) for f in scan.files)
                print(f"[resume] {pre - len(scan.files)} files already done in previous run; "
                      f"continuing with {len(scan.files)}")
            else:
                print(
                    "[resume] no compatible previous queue or journal found (input, output, "
                    "format, quality, or other settings differ); ignoring --resume"
                )

    if not scan.files:
        if found_files:
            print("Nothing left to resume. Every file was already converted.")
            sys.exit(EXIT_OK)
        print("[ERROR] No supported files found.", file=sys.stderr)
        sys.exit(EXIT_INPUT_ERROR)

    if getattr(args, "dedup_warn", False) or getattr(args, "dedup_skip", False):
        try:
            import imagehash  # noqa: F401
            print("[dedup] scanning for near-duplicates...")
            dupes = _dedup_scan(scan.files)
            if dupes:
                print(f"[dedup] found {len(dupes)} near-duplicate pair(s):")
                for fa, fb, dist in dupes[:20]:
                    print(f"  hamming={dist}: {fa.name} <-> {fb.name}")
                if len(dupes) > 20:
                    print(f"  ... and {len(dupes) - 20} more pairs")
                if getattr(args, "dedup_skip", False):
                    groups = _dedup_groups(dupes)
                    skip_set: set[Path] = set()
                    for group in groups:
                        largest = max(group, key=_size_or_zero)
                        skip_set |= set(group) - {largest}
                    pre = len(scan.files)
                    scan.files = [f for f in scan.files if f not in skip_set]
                    scan.total_size = sum(_size_or_zero(f) for f in scan.files)
                    print(f"[dedup] skipped {pre - len(scan.files)} near-duplicates, "
                          f"converting {len(scan.files)} unique files")
            else:
                print("[dedup] no near-duplicates found")
        except ImportError:
            print("[dedup] imagehash not installed — pip install imagehash to enable dedup",
                  file=sys.stderr)

    # Dry run — list and exit
    if args.dry_run:
        print(f"\n[DRY RUN] Would convert {len(scan.files)} files:")
        for f in sorted(scan.files):
            print(f"  {f}")
        sys.exit(EXIT_OK)

    # Proof run — convert N representative files to temp, report, exit
    proof_n = getattr(args, "proof", None)
    if proof_n is not None and proof_n > 0:
        proof_files = scan.files[:proof_n]
        use_temp = not args.output
        if use_temp:
            proof_dir = Path(tempfile.mkdtemp(prefix="imgconverter-proof-"))
        else:
            proof_dir = output_dir
            proof_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n[PROOF] Converting {len(proof_files)} of {len(scan.files)} files to {proof_dir}\n")
        proof_opts = replace(
            _build_convert_options(args, resize_mode=resize_mode,
                                   resize_value=resize_value, input_dir=input_dir),
            in_place=False,
        )
        total_in = 0
        total_out = 0
        for seq_i, f in enumerate(proof_files, start=1):
            r = convert_file(f, proof_dir, seq=seq_i, opts=proof_opts)
            total_in += r.size_before
            total_out += r.size_after if r.success else 0
            status = "OK" if r.success else ("SKIP" if r.skipped else "FAIL")
            ratio = f" ({r.size_after / r.size_before * 100:.0f}%)" if r.success and r.size_before else ""
            print(f"  [{status}] {f.name}: {_fmt_size(r.size_before)} -> {_fmt_size(r.size_after)}{ratio}")
            for warn in r.warnings:
                print(f"    [WARN] {warn}")
        print(f"\n[PROOF] Summary: {_fmt_size(total_in)} -> {_fmt_size(total_out)}")
        if total_in:
            print(f"  Ratio: {total_out / total_in * 100:.1f}% of original")
        print(f"  Settings: format={args.format}, quality={args.quality}")
        if use_temp:
            print(f"  Proof output: {proof_dir}")
            print("  (temp folder. Delete it yourself, or run again with --output to keep the files)")
        sys.exit(EXIT_OK)

    # Disk space check
    if not args.in_place:
        output_dir.mkdir(parents=True, exist_ok=True)
    try:
        estimated = _estimate_output_size(scan.total_size, args.format)
        disk = shutil.disk_usage(str(output_dir))
        if estimated > disk.free:
            print(
                f"[ERROR] Not enough disk space. Estimated output: {_fmt_size(estimated)}, "
                f"available: {_fmt_size(disk.free)}",
                file=sys.stderr,
            )
            sys.exit(EXIT_DISK_FULL)
        if estimated > disk.free * 0.8:
            print(
                f"[WARN] Estimated output ({_fmt_size(estimated)}) exceeds 80% of "
                f"available disk space ({_fmt_size(disk.free)})"
            )
    except (OSError, ValueError):
        pass

    # Convert. The journal is created before any worker starts so every source
    # has a durable queued record, including files that a later cache lookup
    # can skip without invoking the decoder.
    cli_opts = _build_convert_options(args, resize_mode=resize_mode,
                                      resize_value=resize_value,
                                      input_dir=input_dir)
    batch_journal = _open_batch_journal(resume_path) if resume_path else None
    if batch_journal is None:
        resume_path = None
        batch_journal = _start_batch_journal(
            input_dir, output_dir, args, recipe_hash, scan.files,
        )
    batch_id = batch_journal["batch_id"]
    setattr(args, "_journal_batch_id", batch_id)
    setattr(args, "_journal_preset_hash", recipe_hash)
    cli_opts = replace(
        cli_opts,
        journal_batch_id=batch_id,
        journal_output_root=output_dir,
    )
    ok_count = 0
    fail_count = 0
    skip_count = 0
    total = len(scan.files)
    done_count = 0

    print(f"\nConverting {total} files with {args.workers} workers...\n")

    advice = recommend_backend(total, scan.total_size, args.format,
                               not args.strip_metadata)
    if advice:
        print(f"[advisor] {advice}\n")

    t0 = time.perf_counter()
    all_results: list[ConvertResult] = []

    # Multi-frame handling — extract or animate when source has >1 frame.
    if getattr(args, "frames", "first") in ("all", "animate"):
        animated_files = [f for f in scan.files if count_frames(f) > 1]
        if animated_files:
            print(f"[multi-frame] {len(animated_files)} sources have >1 frame; "
                  f"--frames={args.frames} active")
            for f in animated_files:
                _emit_progress("file_start", {
                    "file": str(f),
                    "total": total,
                }, enabled=_progress_on)
                r = _convert_animated_or_sequence(
                    f, output_dir, args.format,
                    extract_frames=(args.frames == "all"),
                    base_dir=input_dir,
                    preserve_structure=not args.no_structure,
                    jpeg_quality=args.quality,
                    strip_metadata=args.strip_metadata,
                    opts=cli_opts,
                )
                done_count += 1
                if r.skipped:
                    skip_count += 1
                    print(f"[SKIP*] {f.name}")
                elif r.success:
                    ok_count += 1
                    print(f"[OK*] {f.name} -> {r.dst.name}{_source_note(r)}")
                else:
                    fail_count += 1
                    print(f"[FAIL*] {f.name}: {r.error}")
                for warn in r.warnings:
                    print(f"[WARN] {f.name}: {warn}")
                all_results.append(r)
                _emit_progress("file_done", {
                    "file": str(r.src),
                    "status": "ok" if r.success else ("skip" if r.skipped else "fail"),
                    "size_before": r.size_before,
                    "size_after": r.size_after,
                    "elapsed": round(r.elapsed, 3),
                    "current": done_count,
                    "total": total,
                }, enabled=_progress_on)
            animated_set = set(animated_files)
            scan.files = [f for f in scan.files if f not in animated_set]

    # Free-threaded Python: ThreadPoolExecutor scales linearly with cores.
    # Older Python: ProcessPoolExecutor bypasses the GIL at fork cost.
    Executor = ThreadPoolExecutor
    if getattr(args, "use_processes", False):
        from concurrent.futures import ProcessPoolExecutor as _PPE
        Executor = _PPE
        print(f"[pool] using process pool (workers={args.workers})")
    elif _gil_status() == "no-gil":
        print(f"[pool] free-threaded interpreter detected; thread-pool will scale linearly")

    worker_opts = cli_opts
    if getattr(args, "use_processes", False):
        # Child processes return their result to the parent; keeping the
        # journal handle out of the pickle avoids competing writers.
        worker_opts = replace(
            cli_opts,
            journal_batch_id=None,
            journal_output_root=None,
        )

    cache_conn = _open_hash_cache() if getattr(args, "use_cache", False) else None
    cache_preset_key = recipe_hash if cache_conn else None
    cache_skipped: list[Path] = []
    if cache_conn:
        pruned = []
        n_files = len(scan.files)
        for idx, f in enumerate(scan.files, 1):
            if idx % 50 == 0 or idx == n_files:
                print(f"\r[cache] checking {idx}/{n_files}...", end="", flush=True)
            try:
                if _cached_output_exists(cache_conn, f, cache_preset_key, in_place=args.in_place):
                    cache_skipped.append(f)
                    continue
            except Exception as exc:
                _diag_log(f"cache lookup failed for {f.name}: {exc}", level="WARNING")
            pruned.append(f)
        if n_files:
            print()
        if cache_skipped:
            print(f"[cache] skipping {len(cache_skipped)} files seen with this preset")
            for cached_file in cache_skipped:
                cached_result = ConvertResult(
                    src=cached_file,
                    skipped=True,
                    size_before=_size_or_zero(cached_file),
                    format=args.format,
                    backend=args.backend,
                )
                cached_result.warnings.append("cache: source already converted with this preset")
                _journal_record_result(cli_opts, cached_result)
        scan.files = pruned
        total = len(scan.files)
    done_paths: set[str] = set()
    failed_paths: set[str] = set()

    if cli_opts.cpu_priority == "low":
        _set_process_priority_low()
    max_inflight = args.workers * 2
    file_iter = iter(_number_files(batch_id if resume_path else None, scan.files))

    pool = Executor(max_workers=args.workers)
    futures: dict = {}
    interrupted = False
    try:

        def _cli_submit_batch():
            while len(futures) < max_inflight:
                try:
                    seq_i, f = next(file_iter)
                except StopIteration:
                    return
                _emit_progress("file_start", {
                    "file": str(f),
                    "total": total,
                }, enabled=_progress_on)
                _journal_transition(cli_opts, f, "converting")
                fut = pool.submit(
                    convert_file, f, output_dir, seq=seq_i,
                    opts=worker_opts,
                )
                futures[fut] = f

        _cli_submit_batch()

        while futures:
            completed = [fut for fut in list(futures) if fut.done()]
            if not completed:
                time.sleep(0.02)
                continue

            for fut in completed:
                try:
                    result = fut.result()
                except Exception as exc:
                    f = futures[fut]
                    result = ConvertResult(
                        src=f,
                        size_before=0,
                        format=args.format,
                        backend=args.backend,
                    )
                    result.error = str(exc)
                del futures[fut]
                _journal_record_result(cli_opts, result)
                all_results.append(result)
                done_count += 1
                if result.skipped:
                    skip_count += 1
                    done_paths.add(str(result.src))
                    print(f"[SKIP] ({done_count}/{total}) {result.src.name}")
                elif result.success:
                    ok_count += 1
                    saved = result.size_before - result.size_after
                    pct = (saved / result.size_before * 100) if result.size_before else 0
                    print(
                        f"[OK] ({done_count}/{total}) {result.src.name} -> {result.dst.name}  "
                        f"({_fmt_size(result.size_before)} -> {_fmt_size(result.size_after)}, "
                        f"{pct:+.1f}%)  [{result.elapsed:.2f}s]{_source_note(result)}"
                    )
                else:
                    fail_count += 1
                    failed_paths.add(str(result.src))
                    print(f"[FAIL] ({done_count}/{total}) {result.src.name}: {result.error}")

                _emit_progress("file_done", {
                    "file": str(result.src),
                    "status": "ok" if result.success else ("skip" if result.skipped else "fail"),
                    "size_before": result.size_before,
                    "size_after": result.size_after,
                    "elapsed": round(result.elapsed, 3),
                    "current": done_count,
                    "total": total,
                }, enabled=_progress_on)

                if _mem_threshold is not None and done_count % max(1, args.workers) == 0:
                    free_pct = _get_free_memory_pct()
                    if free_pct is not None and free_pct < _mem_threshold:
                        print(f"[WARN] memory pressure: {free_pct:.0f}% free < {_mem_threshold}% threshold")

                if result.success and not result.skipped:
                    done_paths.add(str(result.src))
                    if getattr(args, "verify_quality", False):
                        qline = _verify_quality(result.src_trash_path or result.src, result.dst)
                        if qline:
                            print(f"[verify] {result.src.name}: {qline}")
                            result.warnings.append(f"verify: {qline}")
                    if getattr(args, "sidecar_history", False) and result.dst:
                        try:
                            sidecar = result.dst.with_suffix(result.dst.suffix + ".imgconverter.json")
                            _write_text_atomic(sidecar, json.dumps({
                                "version": APP_VERSION,
                                "timestamp": int(time.time()),
                                "src": str(result.src),
                                "src_hash": _file_sha256(_original_file(result)) if _original_file(result) else "deleted",
                                "dst_hash": _file_sha256(result.dst) if result.dst and result.dst.exists() else "",
                                "preset": {
                                    "format": args.format,
                                    "quality": args.quality,
                                    "workers": args.workers,
                                    "resize": args.resize,
                                    "prefix": args.prefix,
                                    "suffix": args.suffix,
                                    "template": getattr(args, "template", None),
                                    "in_place": args.in_place,
                                    "strip_metadata": args.strip_metadata,
                                    "progressive": args.progressive,
                                    "jpegli": args.jpegli,
                                    "chroma_420": args.chroma_420,
                                    "lossless": args.lossless,
                                    "srgb": args.srgb,
                                    "tiff_compression": args.tiff_compression,
                                    "png_level": args.png_level,
                                    "icc": getattr(args, "icc", None),
                                    "watermark": getattr(args, "watermark", None),
                                    "canvas": getattr(args, "canvas", None),
                                    "canvas_bg": getattr(args, "canvas_bg", "transparent"),
                                    "background": getattr(args, "background", "white"),
                                    "tone_map": getattr(args, "tone_map", "none"),
                                    "dpi": getattr(args, "dpi", None),
                                    "target_kb": getattr(args, "target_kb", None),
                                    "target_psnr": getattr(args, "target_psnr", None),
                                    "target_ssimulacra2": getattr(args, "target_ssimulacra2", None),
                                },
                                "result": {
                                    "size_in": result.size_before,
                                    "size_out": result.size_after,
                                    "warnings": list(result.warnings),
                                },
                            }, indent=2, default=str) + "\n")
                        except OSError:
                            pass
                    if cache_conn:
                        try:
                            _remember_conversion(cache_conn, result, cache_preset_key)
                        except Exception as e:
                            _diag_log(f"cache persist failed for {result.src.name}: {e}", level="WARNING")

                for warn in result.warnings:
                    print(f"[WARN] {result.src.name}: {warn}")

            _cli_submit_batch()

        pool.shutdown(wait=True)
    except KeyboardInterrupt:
        interrupted = True
        for future in futures:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)

    if cache_conn:
        try:
            cache_conn.close()
        except Exception:
            pass
    # Successful end-of-batch -> drop queue state so future --resume is a no-op.
    # Preserve every unfinished input when Ctrl-C interrupted the executor.
    if fail_count == 0 and not interrupted:
        _clear_queue_state()
    else:
        _save_queue_state(
            input_dir,
            output_dir,
            args,
            pending=(
                [fp for fp in scan.files
                 if str(fp) not in done_paths and str(fp) not in failed_paths]
                if interrupted else []
            ),
            done=done_paths,
            failed=failed_paths,
        )

    journal_status = (
        "interrupted" if interrupted
        else ("completed_with_errors" if fail_count else "completed")
    )
    _set_batch_journal_status(cli_opts, journal_status)

    wall_time = time.perf_counter() - t0
    speed = ok_count / wall_time if wall_time > 0 else 0
    summary_label = "Cancelled" if interrupted else "Done"
    print(f"\n{summary_label}: {ok_count} converted, {fail_count} failed, "
          f"{skip_count} skipped in {wall_time:.0f}s ({speed:.1f} files/sec)")
    trashed_count = sum(1 for r in all_results if r.src_deleted or r.src_replaced)
    kept_results = [r for r in all_results if r.src_kept_reason]
    if trashed_count:
        print(f"Originals: {trashed_count} moved to the {TRASH_NAME}")
    if kept_results:
        print(f"Originals: {len(kept_results)} kept")
        for r in kept_results[:20]:
            print(f"  {r.src.name}: {r.src_kept_reason}")
        if len(kept_results) > 20:
            print(f"  ... and {len(kept_results) - 20} more")
    _emit_progress("batch_done", {
        "ok": ok_count, "failed": fail_count, "skipped": skip_count,
        "cancelled": interrupted,
        "wall_seconds": round(wall_time, 2), "files_per_sec": round(speed, 1),
    }, enabled=_progress_on)

    # JSON report — structured per-file output for CI / Ansible / cron pipelines.
    report_path = None
    if getattr(args, "report", None):
        report_target = Path(args.report).expanduser()
        memory_sample = _finish_optional_memory_sample(memory_sampler)
        report = build_json_report(
            all_results, input_dir=input_dir, output_dir=output_dir,
            fmt=args.format, backend=args.backend, quality=args.quality, workers=args.workers,
            total=total, ok=ok_count, skipped=skip_count, failed=fail_count,
            cancelled=interrupted, elapsed=wall_time, memory=memory_sample,
        )
        try:
            _write_text_atomic(report_target, json.dumps(report, indent=2, default=str) + "\n")
            print(f"\n[report] wrote {report_target}")
            report_path = report_target
        except OSError as e:
            print(f"[report] failed to write {args.report}: {e}", file=sys.stderr)

    history_record = _build_batch_history_record(
        surface="cli",
        results=all_results,
        options=_cli_history_options(args, resize_mode, resize_value),
        preset_name=getattr(args, "preset", None) or "Manual",
        wall_seconds=wall_time,
        report_path=report_path,
    )
    history_ok, history_error = _append_batch_history(history_record)
    if history_ok:
        print(f"[history] recorded batch {history_record['id']}")
    else:
        print(f"[history] failed to record batch: {history_error}", file=sys.stderr)

    if interrupted:
        exit_code = EXIT_CANCELLED
    elif fail_count == total and total > 0:
        exit_code = EXIT_TOTAL_FAILURE
    elif fail_count > 0:
        exit_code = EXIT_PARTIAL_FAILURE
    else:
        exit_code = EXIT_OK

    when_done = getattr(args, "when_done", "nothing") or "nothing"
    if when_done != "nothing":
        if exit_code == EXIT_OK:
            _execute_when_done(when_done)
        else:
            print(
                f"[when-done] skipped {when_done!r} because {fail_count} "
                f"{'file' if fail_count == 1 else 'files'} failed",
                file=sys.stderr,
            )

    sys.exit(exit_code)


# ── Entry Point ───────────────────────────────────────────────────────────────

class _Transcript(io.TextIOBase):
    """Pass output on and keep a copy. Packaged apps started by Explorer have no output at all."""

    def __init__(self, stream):
        self.stream = stream
        self.kept: list[str] = []

    def write(self, text: str) -> int:
        self.kept.append(text)
        if self.stream is not None:
            self.stream.write(text)
        return len(text)

    def flush(self) -> None:
        # Python flushes once more when this object goes away.
        if self.stream is not None and not self.stream.closed:
            self.stream.flush()


def _show_error_box(text: str) -> None:
    """Show a message without the main window. Waits until it's closed."""
    from PyQt6.QtWidgets import QApplication, QMessageBox
    app = QApplication.instance() or QApplication(sys.argv[:1])  # noqa: F841  must stay alive
    QMessageBox.warning(None, "ImgConverter", text)


def _run_cli_showing_errors(args) -> None:
    """Run a conversion from the file manager, where nobody sees the printed errors."""
    _configure_cli_streams()
    output = _Transcript(sys.stdout)
    errors = _Transcript(sys.stderr)
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            _run_cli(args)
    except SystemExit as exc:
        if exc.code not in (None, EXIT_OK, EXIT_CANCELLED):
            lines = "".join(output.kept + errors.kept).splitlines()
            failed = [line.strip() for line in lines if line.startswith(("[ERROR]", "[FAIL"))]
            shown = failed[:12] or ["The conversion failed."]
            if len(failed) > len(shown):
                shown.append(f"... and {len(failed) - len(shown)} more")
            _show_error_box("\n".join(shown))
        raise


def main():
    parser = _build_parser()
    args = parser.parse_args()
    window = None

    def show_unexpected(error: str, log: Path | None) -> None:
        saved = f"Details: {log}" if log else "The details couldn't be saved."
        if window is not None:
            window.unexpected_error.emit(error, str(log or ""))
        elif gui or args.show_errors:
            _show_error_box(f"ImgConverter hit an unexpected error.\n\n{error}\n\n{saved}")
        else:
            print(f"[ERROR] {error}\n{saved}", file=sys.stderr)

    gui = False
    _install_crash_handler(show_unexpected)

    # --install-deps short-circuit is also handled before imports at module top;
    # argparse path catches the case where the user types the flag after others.
    if getattr(args, "install_deps", False):
        sys.exit(_install_deps(include_optional=True))

    if getattr(args, "list_presets", False):
        _seed_user_preset_dir()
        for name, payload in list_presets().items():
            print(f"  {name}")
            for k, v in sorted(payload.items()):
                print(f"      {k}: {v}")
        sys.exit(EXIT_OK)

    if getattr(args, "history", False):
        print(json.dumps(_batch_history_payload(), indent=2, sort_keys=True, default=str))
        sys.exit(EXIT_OK)

    if getattr(args, "export_preset", None):
        _seed_user_preset_dir()
        name, path = args.export_preset
        if export_preset_bundle(name, Path(path)):
            print(f"[preset] exported '{name}' to {path}")
            sys.exit(EXIT_OK)
        else:
            print(f"[preset] unknown preset: {name}", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)

    if getattr(args, "import_preset", None):
        ok, msg = import_preset_bundle(Path(args.import_preset))
        print(f"[preset] {msg}", file=sys.stderr if not ok else sys.stdout)
        sys.exit(EXIT_OK if ok else EXIT_INPUT_ERROR)

    if getattr(args, "list_plugins", False):
        sys.exit(_list_plugins())
    if getattr(args, "trust_plugin", None):
        ok, msg = _trust_plugin(args.trust_plugin)
        print(msg, file=sys.stderr if not ok else sys.stdout)
        sys.exit(EXIT_OK if ok else EXIT_INPUT_ERROR)
    if getattr(args, "untrust_plugin", None):
        ok, msg = _untrust_plugin(args.untrust_plugin)
        print(msg, file=sys.stderr if not ok else sys.stdout)
        sys.exit(EXIT_OK if ok else EXIT_INPUT_ERROR)

    if getattr(args, "support_bundle", None):
        try:
            written = export_support_bundle(Path(args.support_bundle))
            print(f"[support] wrote {written}")
            sys.exit(EXIT_OK)
        except OSError as e:
            print(f"[support] failed to write bundle: {e}", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)

    if getattr(args, "backend_info", False) or getattr(args, "backend_benchmark", None):
        try:
            benchmark = Path(args.backend_benchmark) if getattr(args, "backend_benchmark", None) else None
            print(json.dumps(build_backend_info(benchmark), indent=2, sort_keys=True))
            sys.exit(EXIT_OK)
        except OSError as e:
            print(f"[backend-info] failed: {e}", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)

    if getattr(args, "format_matrix", False):
        print(json.dumps(build_format_capability_matrix(), indent=2))
        sys.exit(EXIT_OK)

    if getattr(args, "register_shell", False):
        sys.exit(_install_shell_integration(uninstall=False, preset_name=args.preset))
    if getattr(args, "unregister_shell", False):
        sys.exit(_install_shell_integration(uninstall=True))

    if getattr(args, "clear_cache", False):
        try:
            HASH_CACHE_PATH.unlink(missing_ok=True)
            print(f"[cache] removed {HASH_CACHE_PATH}")
        except OSError as e:
            print(f"[cache] failed: {e}", file=sys.stderr)
            sys.exit(EXIT_INPUT_ERROR)
        sys.exit(EXIT_OK)

    _seed_user_preset_dir()
    _warn_below_floor()
    plugins = _load_plugins()
    if plugins:
        print(f"[plugins] loaded: {', '.join(plugins)}")

    if args.input or getattr(args, "files", None) or getattr(args, "stdin_files", False):
        if args.paths:
            parser.error(f"unrecognized arguments: {' '.join(args.paths)} "
                         "(to convert files from the command line, put them after --files)")
        if args.show_errors:
            _run_cli_showing_errors(args)
        else:
            _run_cli(args)
        return

    if not HAS_PYQT6:
        print("[ERROR] PyQt6 is required for GUI mode. Install it:\n"
              "  pip install PyQt6>=6.8\n"
              "Or use CLI mode: imgconverter --input ./photos --format jpeg",
              file=sys.stderr)
        sys.exit(EXIT_DEP_MISSING)

    gui = True
    _log_native_crashes()
    app = QApplication(sys.argv)
    app.setOrganizationName("ImgConverter")
    app.setApplicationName("ImgConverter")
    _install_gui_translator(app, getattr(args, "locale", None))

    branding_icon = _create_app_icon()

    app.setWindowIcon(branding_icon)
    _apply_app_theme(app)
    hints = getattr(app.styleHints(), "accessibility", None)
    if hints is not None:
        hints().contrastPreferenceChanged.connect(lambda *_args: _apply_app_theme(app))

    window = MainWindow()
    window.setWindowIcon(branding_icon)
    window.show()
    if args.paths:
        window._take_paths([Path(path) for path in args.paths])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
