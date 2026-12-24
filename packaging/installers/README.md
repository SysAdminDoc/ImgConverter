# Packaging installers

The Windows exe that PyInstaller builds from `ImgConverter.spec` is the only
packaged install today. Each GitHub release attaches it, and
`gh release download` fetches it. There are no MSI, NSIS, macOS or Linux
installer scripts in this repo.

Build it from a checkout:

```bash
pip install -e .[all,dev]
pyinstaller ImgConverter.spec
```

The exe lands in `dist/`, with `THIRD_PARTY_NOTICES.txt` beside it.

On Windows the build also makes the first-level Windows 11 right-click menu
(`packaging/shellmenu/build_shellmenu.py`): a small C++ DLL, a sparse MSIX
package and its certificate. It needs the Visual Studio C++ build tools and the
Windows SDK (`makeappx`, `signtool`). Each build signs the package with a new
self-signed key and deletes the key right after, so the certificate that
`--register-shell` trusts can't sign anything else.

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
