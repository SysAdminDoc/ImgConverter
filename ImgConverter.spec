# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all
import importlib.util
import sys
from pathlib import Path

# The README lists formats and features that need these. Without one of them the
# packaged app would silently do less, so the build stops.
BUNDLED = ('pillow_heif', 'pillow_jxl', 'rawpy', 'watchdog', 'imagehash', 'ssimulacra2', 'c2pa',
           'resvg_py', 'pypdfium2', 'pypdfium2_raw', 'OpenImageIO', 'gimpformats')
missing = [name for name in BUNDLED if importlib.util.find_spec(name) is None]
if missing:
    raise SystemExit(f"Can't build without {', '.join(missing)}. Run: pip install .[all,dev]")
# The Jpegli encoder is one small extension inside imagecodecs (about 45 MB in
# all), so only that module goes in rather than the whole package.
if importlib.util.find_spec('imagecodecs') is None:
    raise SystemExit("Can't build without imagecodecs. Run: pip install .[all,dev]")

# Every bundled component with its license and source, rebuilt from the
# packages that go into this build.
import runpy
runpy.run_path(str(Path(SPECPATH) / 'tools' / 'third_party_notices.py'), run_name='__main__')

datas = [('icon.png', '.'), ('icon.ico', '.'), ('THIRD_PARTY_NOTICES.txt', '.')]
datas.append(('translations/imgconverter_es.qm', 'translations'))
datas.append(('translations/catalogs.json', 'translations'))

# The first-level Windows 11 right-click menu: a small DLL, its sparse package and
# the certificate --register-shell trusts. Needs the Visual Studio C++ build tools
# and the Windows SDK; without them the build stops rather than ship without it.
if sys.platform == 'win32':
    runpy.run_path(str(Path(SPECPATH) / 'packaging' / 'shellmenu' / 'build_shellmenu.py'))['main']()
    for menu_file in ('ImgConverterMenu.dll', 'ImgConverterMenu.msix', 'ImgConverterMenu.cer'):
        datas.append((f'packaging/shellmenu/out/{menu_file}', 'shellmenu'))
binaries = []
hiddenimports = []


def collect_module(module_name):
    tmp_ret = collect_all(module_name)
    datas.extend(tmp_ret[0])
    binaries.extend(tmp_ret[1])
    hiddenimports.extend(tmp_ret[2])

    # c2pa-python keeps its platform library in a nested ``libs`` directory;
    # collect_all does not consistently classify that DLL across PyInstaller
    # hook releases, so add it explicitly when present.
    try:
        module_spec = importlib.util.find_spec(module_name)
        package_dir = Path(module_spec.origin).parent if module_spec and module_spec.origin else None
        library_dir = package_dir / 'libs' if package_dir else None
        if library_dir and library_dir.is_dir():
            for library in library_dir.iterdir():
                if library.suffix.lower() in {'.dll', '.dylib', '.so'}:
                    binaries.append((str(library), f'{module_name}/libs'))
    except (OSError, ImportError, ModuleNotFoundError):
        pass


for bundled_module in BUNDLED:
    hiddenimports.append(bundled_module)
    collect_module(bundled_module)
# PyInstaller can't see the Cython modules these import, so name them all.
hiddenimports += ['imagecodecs._jpegli', 'imagecodecs._htj2k',
                  'imagecodecs._shared', 'imagecodecs._shared_cython']


a = Analysis(
    ['imgconverter.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['packaging/runtime_hook_mp.py'],
    excludes=['pytest', '_pytest'],  # imagehash and numba bring their tests along
    noarchive=False,
    optimize=2,
)
# Qt's software OpenGL renderer (20 MB). PyInstaller's Qt hook always collects
# it, but the app draws with widgets only and never asks for OpenGL.
a.binaries = [entry for entry in a.binaries if Path(entry[0]).name.lower() != 'opengl32sw.dll']
# Every glibc system has these, and the build machine's copies would need its
# glibc: Debian 12's libstdc++ and libexpat want 2.36, while everything else
# inside runs on 2.34 (Ubuntu 22.04, RHEL 9). libmvec is part of glibc itself.
if sys.platform.startswith('linux'):
    LINUX_SYSTEM_LIBRARIES = {'libstdc++.so.6', 'libgcc_s.so.1', 'libexpat.so.1', 'libmvec.so.1'}
    a.binaries = [entry for entry in a.binaries if Path(entry[0]).name not in LINUX_SYSTEM_LIBRARIES]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ImgConverter',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=['*.pyd', 'Qt6*.dll'],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)

# The release carries the notices beside the exe as well as inside it.
import shutil
shutil.copy2(Path(SPECPATH) / 'THIRD_PARTY_NOTICES.txt', Path(DISTPATH) / 'THIRD_PARTY_NOTICES.txt')
