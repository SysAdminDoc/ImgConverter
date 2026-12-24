"""Build the per-user Windows installer around the PyInstaller exe.

    python packaging/installers/build_installer.py [--exe dist/ImgConverter.exe] [--output dist]

Needs Inno Setup 6 (https://jrsoftware.org/isinfo.php, or
`winget install JRSoftware.InnoSetup`). Writes ImgConverter-Setup-<version>.exe
to the output folder. The installer adds a Start menu entry and puts
ImgConverter in "Open with" for every format the app reads, all under
HKEY_CURRENT_USER, so it never needs an administrator.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "out"
PROG_ID = "ImgConverter.Image"


def app_version() -> str:
    text = (ROOT / "imgconverter.py").read_text(encoding="utf-8")
    return re.search(r'^APP_VERSION\s*=\s*"([0-9.]+)"', text, re.M).group(1)


def input_extensions() -> list[str]:
    sys.path.insert(0, str(ROOT))
    import imgconverter  # noqa: E402  (needs the app's dependencies, like the exe build)
    extensions = set()
    for exts, _available in imgconverter.FORMAT_FAMILIES.values():
        extensions.update(exts)
    return sorted(extensions)


def associations(extensions: list[str]) -> str:
    """Inno Setup [Registry] lines: the ProgID under OpenWithProgids and SupportedTypes."""
    lines = []
    for ext in extensions:
        if not re.fullmatch(r"\.[a-z0-9]+", ext):
            raise SystemExit(f"Unexpected extension {ext!r} in FORMAT_FAMILIES")
        lines += [
            f'Root: HKA; Subkey: "Software\\Classes\\{ext}"; Flags: uninsdeletekeyifempty',
            f'Root: HKA; Subkey: "Software\\Classes\\{ext}\\OpenWithProgids"; ValueType: string; '
            f'ValueName: "{PROG_ID}"; ValueData: ""; Flags: uninsdeletevalue uninsdeletekeyifempty',
            f'Root: HKA; Subkey: "Software\\Classes\\Applications\\{{#AppExe}}\\SupportedTypes"; '
            f'ValueType: string; ValueName: "{ext}"; ValueData: ""',
        ]
    return "\n".join(lines) + "\n"


def iscc() -> Path:
    candidates = [shutil.which("ISCC")]
    for variable, folder in (("LOCALAPPDATA", "Programs"), ("ProgramFiles(x86)", ""), ("ProgramFiles", "")):
        if base := os.environ.get(variable):
            candidates.append(str(Path(base, folder, "Inno Setup 6", "ISCC.exe")))
    for candidate in filter(None, candidates):
        if Path(candidate).is_file():
            return Path(candidate)
    raise SystemExit("Inno Setup 6 isn't installed (ISCC.exe not found). Run: winget install JRSoftware.InnoSetup")


def main(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--exe", type=Path, default=ROOT / "dist" / "ImgConverter.exe")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args(argv)
    exe = args.exe.resolve()
    if not exe.is_file():
        raise SystemExit(f"{exe} doesn't exist. Build it first: pyinstaller ImgConverter.spec")
    if not (ROOT / "THIRD_PARTY_NOTICES.txt").is_file():
        raise SystemExit("THIRD_PARTY_NOTICES.txt is missing. The exe build writes it.")
    OUT.mkdir(exist_ok=True)
    (OUT / "associations.iss").write_text(associations(input_extensions()), encoding="utf-8")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    version = app_version()
    subprocess.run(
        [str(iscc()), "/Q", f"/DAppVersion={version}", f"/DExePath={exe}", f"/DOutputDir={output}",
         str(HERE / "ImgConverter.iss")],
        check=True, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    installer = output / f"ImgConverter-Setup-{version}.exe"
    print(f"[installer] {installer}")
    return installer


if __name__ == "__main__":
    main()
