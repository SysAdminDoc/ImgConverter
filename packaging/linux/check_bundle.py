"""Check what the one-file Linux binary needs from the system it runs on.

    python packaging/linux/check_bundle.py dist/ImgConverter

Unpacks the libraries inside the binary the way it does when it starts, runs
ldd on each, and fails if one that always loads can't find a system library.
Qt plugins that load only on some desktops (GTK themes, Wayland, input
methods) are listed but don't fail the check. The last line printed is the
newest glibc version anything inside needs and the oldest GCC whose libstdc++
has every GLIBCXX version they use: the .deb's libc6 and libstdc++6 floors.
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


# The GCC release whose libstdc++ first has each GLIBCXX_3.4.N symbol version
# (from libstdc++'s ABI policy page), for the .deb's libstdc++6 floor.
GCC_FOR_GLIBCXX = {25: "8", 26: "9", 27: "9.2", 28: "9.3", 29: "11", 30: "12", 31: "13", 32: "13.2",
                   33: "14", 34: "15"}


def always_loaded(name: str) -> bool:
    if "/plugins/" not in f"/{name}":
        return True
    return any(part in name for part in ALWAYS_LOADED_PLUGINS)


def glibc_floor(objdump_output: str) -> tuple[int, int]:
    found = [(int(major), int(minor)) for major, minor in re.findall(r"\bGLIBC_(\d+)\.(\d+)\b", objdump_output)]
    return max(found, default=(2, 2))


def glibcxx_need(objdump_output: str) -> int:
    """The newest GLIBCXX_3.4.N this library uses, as N (0 when it uses none)."""
    return max((int(n) for n in re.findall(r"\bGLIBCXX_3\.4\.(\d+)\b", objdump_output)), default=0)


def gcc_for(glibcxx: int) -> str | None:
    """The oldest GCC whose libstdc++ has GLIBCXX_3.4.<glibcxx>, or None when the table is too old to say."""
    if glibcxx == 0:
        return "0"
    if glibcxx > max(GCC_FOR_GLIBCXX):
        return None
    # Anything older than the table is in every libstdc++ a distro still ships.
    return GCC_FOR_GLIBCXX[max(glibcxx, min(GCC_FOR_GLIBCXX))]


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
        floors, cxx = {}, {}
        failed = False
        for elf in [binary, *sorted(elves)]:
            name = binary.name if elf == binary else elf.relative_to(root).as_posix()
            symbols = subprocess.run(["objdump", "-T", str(elf)], capture_output=True, text=True).stdout
            floors[name], cxx[name] = glibc_floor(symbols), glibcxx_need(symbols)
            if elf == binary:
                continue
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
        glibcxx = max(cxx.values())
        gcc = gcc_for(glibcxx)
        users = sorted(name for name, needs in cxx.items() if needs == glibcxx)
        if gcc is None:
            print(f"GLIBCXX_3.4.{glibcxx} (used by {', '.join(users[:4])}) is newer than GCC_FOR_GLIBCXX knows: add it")
            return 1
        if glibcxx:
            print(f"libstdc++ from GCC {gcc} or newer is needed for GLIBCXX_3.4.{glibcxx}, used by {', '.join(users[:4])}"
                  + (f" and {len(users) - 4} more" if len(users) > 4 else ""))
        print(f"{floor[0]}.{floor[1]} {gcc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
