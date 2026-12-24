"""Check what the one-file Linux binary needs from the system it runs on.

    python packaging/linux/check_bundle.py dist/ImgConverter

Unpacks the libraries inside the binary the way it does when it starts, runs
ldd on each, and fails if one that always loads can't find a system library.
Qt plugins that load only on some desktops (GTK themes, Wayland, input
methods) are listed but don't fail the check. The last line printed is the
newest glibc version anything inside needs: the .deb's libc6 floor.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Qt plugins every start, or every picture, can load. Other plugins load only
# when the desktop asks for them, and Qt carries on without them.
ALWAYS_LOADED_PLUGINS = ("platforms/libqxcb.so", "xcbglintegrations/", "imageformats/", "iconengines/", "styles/")


def always_loaded(name: str) -> bool:
    if "/plugins/" not in f"/{name}":
        return True
    return any(part in name for part in ALWAYS_LOADED_PLUGINS)


def glibc_floor(objdump_output: str) -> tuple[int, int]:
    found = [(int(major), int(minor)) for major, minor in re.findall(r"\bGLIBC_(\d+)\.(\d+)\b", objdump_output)]
    return max(found, default=(2, 2))


def missing_libraries(ldd_output: str) -> list[str]:
    return sorted({line.split("=>")[0].strip() for line in ldd_output.splitlines() if "not found" in line})


def unpack(binary: Path, into: Path) -> list[Path]:
    from PyInstaller.archive.readers import CArchiveReader
    archive = CArchiveReader(str(binary))
    elves = []
    for name in archive.toc:
        data = archive.extract(name)
        if not isinstance(data, bytes) or data[:4] != b"\x7fELF":
            continue
        target = into / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        elves.append(target)
    return elves


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python packaging/linux/check_bundle.py <one-file binary>", file=sys.stderr)
        return 2
    binary = Path(argv[0])
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        elves = unpack(binary, root)
        if not elves:
            print(f"{binary}: no libraries inside, so it isn't a PyInstaller one-file binary", file=sys.stderr)
            return 1
        # The binary puts its own folder on the library path when it starts.
        env = dict(os.environ, LD_LIBRARY_PATH=str(root))
        floors = {binary.name: glibc_floor(subprocess.run(["objdump", "-T", str(binary)], capture_output=True,
                                                          text=True).stdout)}
        failed = False
        for elf in sorted(elves):
            name = elf.relative_to(root).as_posix()
            floors[name] = glibc_floor(subprocess.run(["objdump", "-T", str(elf)], capture_output=True,
                                                      text=True).stdout)
            missing = missing_libraries(subprocess.run(["ldd", str(elf)], capture_output=True, text=True,
                                                       env=env).stdout)
            if missing:
                failed |= always_loaded(name)
                kind = "needs" if always_loaded(name) else "(optional plugin) needs"
                print(f"{name} {kind}: {', '.join(missing)}")
        floor = max(floors.values())
        newest = sorted(name for name, needs in floors.items() if needs == floor)
        print(f"{len(elves)} libraries checked; glibc {floor[0]}.{floor[1]} is needed by {', '.join(newest[:8])}"
              + (f" and {len(newest) - 8} more" if len(newest) > 8 else ""))
        print(f"{floor[0]}.{floor[1]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
