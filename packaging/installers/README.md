# Packaging installers

Windows gets two downloads: the one-file exe that PyInstaller builds from
`ImgConverter.spec`, and a per-user installer wrapped around it. Linux gets the
same one-file binary plus a `.deb` and a Flatpak (see Linux packages below).
There are no macOS installer scripts in this repo yet.

Build it from a checkout:

```bash
pip install -e .[all,dev]
pyinstaller ImgConverter.spec
```

The exe lands in `dist/`, with `THIRD_PARTY_NOTICES.txt` beside it.

## Windows installer

`ImgConverter.iss` is an Inno Setup 6 script. Build it after the exe:

```bash
python packaging/installers/build_installer.py
```

That writes `dist/ImgConverter-Setup-<version>.exe`. The script reads the
input formats from `FORMAT_FAMILIES` and writes `out/associations.iss`, so
"Open with" always matches what the app can read. Everything goes under
`HKEY_CURRENT_USER` and `%LOCALAPPDATA%\Programs\ImgConverter`, so setup
runs without elevation. An optional task runs `--register-shell`, and the
uninstaller runs `--unregister-shell`. Test it silently with
`ImgConverter-Setup-<version>.exe /VERYSILENT /SUPPRESSMSGBOXES` and remove it
with `unins000.exe /VERYSILENT` from the install folder. The release gate
builds the installer from the exe it just tested.

On Windows the build also makes the first-level Windows 11 right-click menu
(`packaging/shellmenu/build_shellmenu.py`): a small C++ DLL, a sparse MSIX
package and its certificate. It needs the Visual Studio C++ build tools and the
Windows SDK (`makeappx`, `signtool`). Each build signs the package with a new
self-signed key and deletes the key right after, so the certificate that
`--register-shell` trusts can't sign anything else.

## Linux packages

`packaging/linux/build_in_vm.py` builds the Linux downloads in a throwaway
Debian 12 guest under QEMU, so it runs on Windows, macOS or Linux without
Docker, containers or WSL:

```bash
python packaging/linux/build_in_vm.py --qemu /path/to/qemu-system-x86_64
```

It needs git and QEMU. The first run downloads Debian's cloud image (about
350 MB, checked against Debian's `SHA512SUMS`) into the user cache folder
(`%LOCALAPPDATA%\imgconverter-vm` on Windows). The guest gets its job and
sends the results back through a small web server on 127.0.0.1, which it
reaches as 10.0.2.2, so it needs no SSH. QEMU uses WHPX, KVM or HVF when it
can and falls back to slow emulation otherwise. The guest gets 3 GB of memory
and 2 CPUs unless you pass `--memory` and `--cpus`, and its disk is deleted
afterwards unless you pass `--keep`. Everything lands in `dist/linux/`:

- `ImgConverter-Linux-x86_64`, the one-file binary. Python 3.12 comes from
  uv, because Debian 12's own is 3.11 and imagecodecs and NumPy need 3.12.
- `imgconverter_<version>_amd64.deb`, which installs it as
  `/usr/bin/imgconverter` with a menu entry, icons and "Open with" for every
  type the app reads (`desktop_entry.py` writes that list from
  `FORMAT_FAMILIES`).
- `ImgConverter-<version>-x86_64.flatpak`, the same binary on the freedesktop
  26.08 runtime, built from `io.github.SysAdminDoc.ImgConverter.yml`. Flathub
  wants the Python packages and their C libraries built from source, so this
  manifest is for local builds only.
- `bundle-check.txt`, `linux-window.png`, `flatpak-window.png` and `build.log`.

`build.sh` is what runs in the guest. `check_bundle.py` unpacks the binary's
libraries and runs `ldd` on each with only the .deb's dependencies installed,
so a missing system library stops the build. It also finds the newest glibc
any of them needs, which becomes the .deb's `libc6` floor (2.34 today, set by
Qt), and the oldest GCC whose libstdc++ has every `GLIBCXX` version they use,
which becomes its `libstdc++6` floor (GCC 11). `ImgConverter.spec` leaves
libstdc++, libgcc_s, libexpat and libmvec to the system on Linux, because
Debian 12's copies would raise the glibc floor to 2.36. The guest converts a
test picture with the binary, the installed .deb and the Flatpak, and opens
the window of each under Xvfb for the screenshots. Nothing is published.

Add `--try-on ubuntu-22.04` to install the binary and the `.deb` in a fresh
Ubuntu 22.04 guest afterwards with `try_packages.sh`. apt checks the `.deb`'s
dependencies against Ubuntu's own packages, and the guest converts a test
picture with each and saves `ubuntu-22.04-window.png`. `--no-build` tries what
is already in `dist/linux/` instead of building again.

Add `--flathub` to build the app the way Flathub does, in its own Debian 12
guest with `build_flathub.sh`. `flathub/io.github.SysAdminDoc.ImgConverter.json`
puts it on KDE's runtime with Riverbank's PyQt base app and compiles libde265,
libheif, Pillow and pillow-heif from their pinned source releases, so nothing
comes from the PyInstaller binary. The guest builds it with Flathub's own
builder, org.flatpak.Builder, and the options Flathub uses, converts a JPEG and
a HEIC to PNG, WebP and AVIF, opens the window under Xvfb, and runs
`flatpak-builder-lint` on the metainfo, the manifest and the built repository.
Its results are the `flathub-*` files in `dist/linux/`. The guest keeps Flatpak's runtimes on a second disk,
`flatpak.qcow2` beside the cached Debian image, so only the first run
downloads them. The build also compiles LibRaw and rawpy for camera RAW files
and adds gimpformats for GIMP files. The JPEG XL plugin and resvg-py are Rust,
so the manifest adds the Rust SDK extension and builds maturin itself, with every
crate listed in `flathub/cargo-sources-*.json` for the offline build. Those lists
come from flatpak-builder-tools' `cargo/flatpak-cargo-generator.py` run on each
sdist's `Cargo.lock`, so make them again whenever one of these versions changes.
The guest converts a small DNG, an XCF and an SVG, and writes and reads a JPEG XL.

## Unsigned release trust artifacts

Every PyInstaller release asset is accompanied by:

- `<artifact>.sha256` — per-binary SHA-256 line.
- `<artifact>.dependencies.txt` — sorted `pip freeze --all` for the build.
- `<artifact>.sbom.json` — minimal dependency SBOM with package names,
  versions, and PyPI purl values where available.
- `<artifact>.provenance.json` — repository, commit, build OS,
  PyInstaller args, unsigned flag, and binary hash.
- `SHA256SUMS` — release-level checksum manifest for all uploaded binaries.

Verification before wrapping an installer:

```bash
sha256sum -c SHA256SUMS
jq '.unsigned, .sha256' ImgConverter-Windows-x64.exe.provenance.json
```

## conda-forge

`packaging/conda-forge/meta.yaml` is the conda-forge recipe template.
On each release:
1. Compute the source-tarball sha256: `gh release download vX.Y.Z` then
   `sha256sum ImgConverter-X.Y.Z.tar.gz`.
2. Update `version` and `sha256` in `meta.yaml`.
3. Submit a PR to https://github.com/conda-forge/staged-recipes for the
   initial submission, or to the feedstock repo for subsequent updates.

## Repo-side reference

- [requirements.txt](../../requirements.txt) — pinned runtime floors
- [pyproject.toml](../../pyproject.toml) — package metadata + entry point
