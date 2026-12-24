#!/usr/bin/env bash
# Builds the Linux one-file binary and a .deb into dist/linux, plus a Flatpak
# bundle with --flatpak. Run it on a Debian or Ubuntu box (or the build VM that
# packaging/linux/vm/linux_vm.py starts) from any folder.
# Needs: python3-venv, python3-dev, binutils, dpkg-dev, and the libraries Qt's
# xcb plugin links to (libxcb-cursor0, libxcb-icccm4, libxcb-image0,
# libxcb-keysyms1, libxcb-render-util0, libxcb-util1, libxcb-xkb1,
# libxkbcommon-x11-0) so PyInstaller bundles them; flatpak and flatpak-builder
# for --flatpak.
set -euo pipefail
cd "$(dirname "$0")/../.."

flatpak=0
[ "${1:-}" = "--flatpak" ] && flatpak=1

app_id=io.github.SysAdminDoc.ImgConverter
version=$(sed -n 's/^APP_VERSION = "\(.*\)"$/\1/p' imgconverter.py)
[ -n "$version" ] || { echo "APP_VERSION not found in imgconverter.py" >&2; exit 1; }
out=dist/linux
work=build/linux
rm -rf "$out" "$work/dist" "$work/work" "$work/deb" "$work/flatpak" "$work/repo"
mkdir -p "$out" "$work"

# A venv kept between runs, so a rebuild only fetches what changed.
[ -x "$work/venv/bin/python" ] || python3 -m venv "$work/venv"
"$work/venv/bin/python" -m pip install --quiet --upgrade pip
"$work/venv/bin/python" -m pip install --quiet ".[all,dev]"
"$work/venv/bin/pyinstaller" --noconfirm --clean --log-level WARN \
    --distpath "$work/dist" --workpath "$work/work" ImgConverter.spec
cp "$work/dist/ImgConverter" "$out/ImgConverter"
"$work/venv/bin/python" -c "import sys; from PIL import Image; Image.open('icon.png').convert('RGBA').resize((256, 256), Image.Resampling.LANCZOS).save(sys.argv[1])" "$out/icon-256.png"

# The .deb puts the one-file binary on PATH with a menu entry and an icon.
deb="$work/deb"
install -Dm755 "$out/ImgConverter" "$deb/usr/bin/imgconverter"
install -Dm644 "packaging/linux/$app_id.desktop" "$deb/usr/share/applications/$app_id.desktop"
install -Dm644 "$out/icon-256.png" "$deb/usr/share/icons/hicolor/256x256/apps/$app_id.png"
install -Dm644 LICENSE "$deb/usr/share/doc/imgconverter/copyright"
install -Dm644 THIRD_PARTY_NOTICES.txt "$deb/usr/share/doc/imgconverter/THIRD_PARTY_NOTICES.txt"
size_kb=$(du -sk "$deb/usr" | cut -f1)
mkdir -p "$deb/DEBIAN"
cat > "$deb/DEBIAN/control" <<EOF
Package: imgconverter
Version: $version
Section: graphics
Priority: optional
Architecture: amd64
Maintainer: SysAdminDoc <SysAdminDoc@users.noreply.github.com>
Installed-Size: $size_kb
Depends: libc6 (>= 2.28), libgl1, libegl1, libfontconfig1, libfreetype6, libdbus-1-3, libxkbcommon0, libxkbcommon-x11-0, libxcb-cursor0, libxcb-icccm4, libxcb-keysyms1, libxcb-shape0, libxcb-xinerama0
Homepage: https://github.com/SysAdminDoc/ImgConverter
Description: Batch image converter for HEIC, AVIF, WebP, JPEG XL and more
 Converts, resizes and compresses pictures in batches, from a window or the
 command line (imgconverter --files PICTURES --format webp).
EOF
dpkg-deb --root-owner-group --build "$deb" "$out/imgconverter_${version}_amd64.deb"

if [ "$flatpak" = 1 ]; then
    flatpak --user remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
    flatpak-builder --user --install-deps-from=flathub --force-clean --disable-rofiles-fuse \
        --repo="$work/repo" "$work/flatpak" "packaging/linux/$app_id.yml"
    flatpak build-bundle "$work/repo" "$out/ImgConverter-$version.flatpak" "$app_id"
fi

ls -l "$out"
