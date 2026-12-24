"""Write THIRD_PARTY_NOTICES.txt from the packages the Windows app bundles.

ImgConverter.spec runs this before every build, so the notices always match
the versions that went into the exe. Run it by hand after changing packages:

    python tools/third_party_notices.py
"""
from __future__ import annotations

import platform
import re
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "THIRD_PARTY_NOTICES.txt"

# What ImgConverter.spec bundles, plus the GUI toolkit and Pillow itself.
BUNDLED = (
    "PyQt6", "pillow", "pillow-heif", "pillow-jxl-plugin", "rawpy", "watchdog",
    "ImageHash", "ssimulacra2", "c2pa-python", "imagecodecs", "resvg-py", "pypdfium2",
    "OpenImageIO", "gimpformats",
)
# Native libraries inside those wheels. Their license texts come with the
# wheel's own license files below.
INCLUDES = {
    "pillow": "libjpeg-turbo, libpng, zlib, libtiff, libwebp, OpenJPEG, LittleCMS, FreeType, libavif, dav1d, libaom",
    "pillow-heif": "libheif (LGPL-3.0-or-later), libde265 (LGPL-3.0-or-later), x265 (GPL-2.0-or-later)",
    "pillow-jxl-plugin": "libjxl (BSD-3-Clause)",
    "rawpy": "LibRaw (LGPL-2.1-only or CDDL-1.0)",
    "imagecodecs": "Jpegli from libjxl (BSD-3-Clause) and OpenJPH (BSD-2-Clause); only those modules are bundled",
    "resvg-py": "resvg (Apache-2.0 OR MIT)",
    "OpenImageIO": "OpenImageIO (Apache-2.0) with OpenEXR, Imath, libtiff, libpng and libjpeg-turbo, each under its own license",
    "pypdfium2": "PDFium (BSD-3-Clause and Apache-2.0, with its own third-party libraries)",
    "PyQt6-Qt6": "Qt 6 libraries (LGPL-3.0-only)",
}
SOURCE_FALLBACK = {
    "c2pa-python": "https://github.com/contentauth/c2pa-python",
    "PyQt6-Qt6": "https://download.qt.io/official_releases/qt/",
}
LICENSE_FALLBACK = {
    "c2pa-python": "MIT OR Apache-2.0. Texts: https://github.com/contentauth/c2pa-python",
}


def _key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _closure(roots: tuple[str, ...]) -> list[metadata.Distribution]:
    """The roots and everything they need at run time, each once."""
    found: dict[str, metadata.Distribution] = {}
    todo = list(roots)
    while todo:
        name = todo.pop()
        if _key(name) in found:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        found[_key(name)] = dist
        for requirement in dist.requires or []:
            if "extra ==" not in requirement:
                todo.append(re.split(r"[ ;<>=!~\[(]", requirement, maxsplit=1)[0])
    return sorted(found.values(), key=lambda dist: _key(dist.metadata["Name"]))


def _license(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    if expression := meta.get("License-Expression"):
        return expression
    text = (meta.get("License") or "").strip()
    if text and len(text) <= 40 and "\n" not in text:
        return text
    classifiers = [c.split(" :: ")[-1] for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    return "; ".join(classifiers) or LICENSE_FALLBACK.get(meta["Name"], "see the text below")


def _source(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    urls = {}
    for entry in meta.get_all("Project-URL") or []:
        label, _, url = entry.partition(",")
        urls[label.strip().lower()] = url.strip()
    for label in ("source", "source code", "repository", "code", "github", "homepage"):
        if label in urls:
            return urls[label]
    return SOURCE_FALLBACK.get(meta["Name"]) or meta.get("Home-page") or "https://pypi.org/project/" + meta["Name"]


def _license_texts(dist: metadata.Distribution) -> list[tuple[str, str]]:
    texts = []
    for file in dist.files or []:
        name = str(file).replace("\\", "/")
        if ".dist-info/" not in name or not re.search(r"licen[cs]e|copying|notice", name.split("/")[-1], re.I):
            continue
        try:
            text = Path(file.locate()).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        texts.append((name.split(".dist-info/", 1)[1], text))
    return texts


def notices() -> str:
    rule = "=" * 78
    try:
        bootloader = metadata.version("pyinstaller")
    except metadata.PackageNotFoundError:
        bootloader = "unknown"
    parts = [
        "Third-party software in ImgConverter for Windows",
        "",
        "ImgConverter's own code is under the MIT license (LICENSE). The Windows app",
        "also contains the software below, each under its own license. PyQt6,",
        "pillow-jxl-plugin and x265 are under the GNU GPL, so the app as a whole is",
        "distributed under the GNU GPL version 3. The source of each part is at the",
        "address listed for it, and ImgConverter's source is at",
        "https://github.com/SysAdminDoc/ImgConverter.",
        "",
        rule,
        f"Python {platform.python_version()}",
        "License: PSF-2.0",
        "Source: https://www.python.org/downloads/source/",
        "",
        rule,
        f"PyInstaller bootloader {bootloader}",
        "License: GPL-2.0-or-later WITH Bootloader-exception",
        "Source: https://github.com/pyinstaller/pyinstaller",
        "",
    ]
    for dist in _closure(BUNDLED + ("PyQt6-Qt6",)):
        name = dist.metadata["Name"]
        parts += [rule, f"{name} {dist.version}", f"License: {_license(dist)}", f"Source: {_source(dist)}"]
        if includes := INCLUDES.get(name) or INCLUDES.get(_key(name)):
            parts.append(f"Includes: {includes}")
        for file_name, text in _license_texts(dist):
            parts += ["", f"--- {file_name} ---", "", text.strip()]
        parts.append("")
    return "\n".join(parts) + "\n"


def main(path: Path = OUTPUT) -> Path:
    path.write_text(notices(), encoding="utf-8", newline="\n")
    return path


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(f"wrote {main()}")
