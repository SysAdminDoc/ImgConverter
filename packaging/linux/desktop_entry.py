"""Write ImgConverter's freedesktop .desktop file, listing every type the app reads.

    python packaging/linux/desktop_entry.py <output.desktop>

The MIME types come from the input formats in FORMAT_FAMILIES, so "Open with"
in file managers always matches what the app can read. The names are
shared-mime-info's, plus the older names some still-supported distributions
use for the same types.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Extension -> MIME types, from shared-mime-info's freedesktop.org.xml.
MIME_TYPES = {
    ".jpg": ("image/jpeg",), ".jpeg": ("image/jpeg",), ".jpe": ("image/jpeg",), ".jfif": ("image/jpeg",),
    ".png": ("image/png",),
    ".heic": ("image/heif", "image/heic"), ".heif": ("image/heif", "image/heic"),
    ".hif": ("image/heif", "image/heic"),
    ".avif": ("image/avif",),
    ".webp": ("image/webp",),
    ".tif": ("image/tiff",), ".tiff": ("image/tiff",),
    ".bmp": ("image/bmp",),
    ".jp2": ("image/jp2",), ".jpx": ("image/jpx",),
    ".j2k": ("image/j2c", "image/x-jp2-codestream"), ".j2c": ("image/j2c", "image/x-jp2-codestream"),
    ".jpc": ("image/j2c", "image/x-jp2-codestream"),
    ".ico": ("image/vnd.microsoft.icon",), ".cur": ("image/x-win-bitmap",),
    ".gif": ("image/gif",),
    ".jxl": ("image/jxl",),
    ".arw": ("image/x-sony-arw",), ".cr2": ("image/x-canon-cr2",), ".cr3": ("image/x-canon-cr3",),
    ".dng": ("image/x-adobe-dng",), ".nef": ("image/x-nikon-nef",), ".orf": ("image/x-olympus-orf",),
    ".raf": ("image/x-fuji-raf",), ".rw2": ("image/x-panasonic-rw2",),
    ".qoi": ("image/qoi",),
    ".svg": ("image/svg+xml",), ".svgz": ("image/svg+xml-compressed",),
    ".pdf": ("application/pdf",),
    ".psd": ("image/vnd.adobe.photoshop",),
    ".fit": ("application/fits", "image/fits"), ".fits": ("application/fits", "image/fits"),
    ".fts": ("application/fits", "image/fits"),
    ".exr": ("image/x-exr",),
    ".dpx": ("image/dpx",),
    ".xcf": ("image/x-xcf",),
}
# Extensions shared-mime-info has no type for, so no .desktop file can claim them.
NO_MIME_TYPE = {".cin"}


def input_extensions() -> list[str]:
    sys.path.insert(0, str(ROOT))
    import imgconverter  # noqa: E402  (needs the app's dependencies, like the binary build)
    extensions = set()
    for exts, _available in imgconverter.FORMAT_FAMILIES.values():
        extensions.update(exts)
    return sorted(extensions)


def mime_types(extensions) -> list[str]:
    unknown = sorted(set(extensions) - MIME_TYPES.keys() - NO_MIME_TYPE)
    if unknown:
        raise SystemExit(f"No MIME type listed for {', '.join(unknown)}: add it to MIME_TYPES or NO_MIME_TYPE")
    return sorted({kind for ext in extensions if ext in MIME_TYPES for kind in MIME_TYPES[ext]})


def desktop_entry(extensions) -> str:
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=ImgConverter",
        "GenericName=Image Converter",
        "Comment=Convert batches of images between formats, keeping their metadata",
        "Exec=imgconverter %F",
        "Icon=imgconverter",
        "Terminal=false",
        "Categories=Graphics;Qt;",
        "Keywords=convert;heic;avif;webp;jpeg;jxl;raw;batch;",
        "MimeType=" + "".join(f"{kind};" for kind in mime_types(extensions)),
        "",
    ])


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python packaging/linux/desktop_entry.py <output.desktop>", file=sys.stderr)
        return 2
    Path(argv[0]).write_text(desktop_entry(input_extensions()), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
