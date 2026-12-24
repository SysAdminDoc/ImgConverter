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

`packaging/linux/build_linux.sh` runs on Debian or Ubuntu. It builds the
one-file binary from the same spec and wraps it in
`imgconverter_<version>_amd64.deb`, which adds a menu entry, an icon and
"Open with" for the formats the app reads. With `--flatpak` it also makes
`ImgConverter-<version>.flatpak` on the freedesktop 26.08 runtime. Then
`smoke_linux.sh` converts a picture with the binary and with the installed
`.deb`, and with `--flatpak` starts the Flatpak under Xvfb and saves a
screenshot. Everything lands in `dist/linux`.

From Windows, one command does all of that in a Debian 13 guest:

```bash
python packaging/linux/vm/linux_vm.py --qemu <path to qemu-system-x86_64.exe>
```

It downloads Debian's cloud image once and checks it against Debian's
`SHA512SUMS`. Then it boots an overlay disk under WHPX, copies the working
tree in over ssh, runs both scripts and copies `dist/linux` back. The guest
lives in `~/VMs/imgconverter-linux` and keeps its packages and venv between
runs, so `--fresh` is there when you want a clean disk. It takes 1.5 GB of
memory and 2 CPUs unless you pass `--mem` and `--smp`. On Linux it uses KVM.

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
