#!/usr/bin/env bash
# Build ImgConverter's Linux one-file binary and .deb on Debian 12, then try both.
#
#   bash packaging/linux/build.sh [<url to send results to>]
#
# build_in_vm.py runs this as root inside a throwaway Debian 12 cloud guest and
# passes its own address, so the results come back to the host over HTTP. With
# no URL they stay in dist/linux/. It installs packages and the .deb, so run it
# only on a machine that's meant for it.
set -euo pipefail

SEND_TO=${1:-}
# cloud-init runs this without HOME, and flatpak needs one.
export HOME=${HOME:-$(getent passwd "$(id -un)" | cut -d: -f6)}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$SRC/dist/linux
WORK=$(mktemp -d)
mkdir -p "$OUT"

# Send back whatever was made, also when a later step fails.
send_results() {
    local status=$?
    if [ -n "$SEND_TO" ]; then
        for file in "$OUT"/*; do
            [ -f "$file" ] && curl -fsS --retry 3 -T "$file" "$SEND_TO/out/$(basename "$file")" || true
        done
    fi
    exit "$status"
}
trap send_results EXIT

# What Qt's X11 and Wayland platform plugins load from the system. The .deb depends on this
# list, and check_bundle.py proves nothing else is missing. Only these and the
# build tools are installed when it runs, so test-only packages can't hide a gap.
RUNTIME=(libc6 libfontconfig1 libfreetype6 libdbus-1-3 libgl1 libegl1 libglib2.0-0 libx11-6 libx11-xcb1
         libxkbcommon0 libxkbcommon-x11-0 libxcb1 libxcb-cursor0 libxcb-glx0 libxcb-icccm4 libxcb-image0
         libxcb-keysyms1 libxcb-randr0 libxcb-render0 libxcb-render-util0 libxcb-shape0 libxcb-shm0
         libxcb-sync1 libxcb-util1 libxcb-xfixes0 libxcb-xinerama0 libxcb-xkb1 libwayland-client0
         libwayland-cursor0 libwayland-egl1 fonts-dejavu-core)

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends python3-venv binutils dpkg-dev curl "${RUNTIME[@]}"

# Python 3.12 from uv (python-build-standalone, built for glibc 2.17), because
# Debian 12's own is 3.11 and imagecodecs and NumPy need 3.12 now.
python3 -m venv "$WORK/uv"
"$WORK/uv/bin/pip" install -q uv
"$WORK/uv/bin/uv" python install 3.12
"$WORK/uv/bin/uv" venv -q --seed --python 3.12 "$WORK/venv"
# shellcheck disable=SC1091
. "$WORK/venv/bin/activate"
pip install -q --upgrade pip
pip install -q "$SRC[all,dev]"
cd "$SRC"
VERSION=$(python3 -c 'import re; print(re.search(r"^APP_VERSION\s*=\s*\"([0-9.]+)\"", open("imgconverter.py", encoding="utf-8").read(), re.M).group(1))')

rm -rf build dist/ImgConverter
pyinstaller --noconfirm --log-level WARN ImgConverter.spec
python3 packaging/linux/check_bundle.py dist/ImgConverter | tee "$OUT/bundle-check.txt"
GLIBC=$(tail -1 "$OUT/bundle-check.txt")
BIN=$OUT/ImgConverter-Linux-x86_64
cp dist/ImgConverter "$BIN"
apt-get install -y -q --no-install-recommends desktop-file-utils xvfb xauth

# The .deb: the binary as /usr/bin/imgconverter, its menu entry and icons.
PKG=$WORK/imgconverter_${VERSION}_amd64
install -Dm755 dist/ImgConverter "$PKG/usr/bin/imgconverter"
python3 packaging/linux/desktop_entry.py "$WORK/imgconverter.desktop"
desktop-file-validate "$WORK/imgconverter.desktop"
install -Dm644 "$WORK/imgconverter.desktop" "$PKG/usr/share/applications/imgconverter.desktop"
for size in 256 512; do
    python3 -c "import sys; from PIL import Image; Image.open('icon.png').resize(($size, $size), Image.LANCZOS).save(sys.argv[1])" \
        "$OUT/icon-$size.png"
    install -Dm644 "$OUT/icon-$size.png" "$PKG/usr/share/icons/hicolor/${size}x${size}/apps/imgconverter.png"
done
install -Dm644 LICENSE "$PKG/usr/share/doc/imgconverter/copyright"
install -Dm644 THIRD_PARTY_NOTICES.txt "$PKG/usr/share/doc/imgconverter/THIRD_PARTY_NOTICES.txt"
depends=$(printf '%s, ' "${RUNTIME[@]/#libc6/libc6 (>= $GLIBC)}")
mkdir -p "$PKG/DEBIAN"
cat > "$PKG/DEBIAN/control" <<EOF
Package: imgconverter
Version: $VERSION
Architecture: amd64
Maintainer: SysAdminDoc <https://github.com/SysAdminDoc/ImgConverter/issues>
Installed-Size: $(du -sk "$PKG/usr" | cut -f1)
Depends: ${depends%, }
Section: graphics
Priority: optional
Homepage: https://github.com/SysAdminDoc/ImgConverter
Description: batch image converter that keeps metadata
 Converts JPEG, PNG, HEIC, AVIF, WebP, JPEG XL, camera RAW, TIFF and more
 to JPEG, PNG, WebP, AVIF, TIFF, JPEG XL or HTJ2K, keeping EXIF, XMP, color
 profiles and HDR gain maps where the format can hold them.
EOF
DEB=$OUT/imgconverter_${VERSION}_amd64.deb
dpkg-deb --root-owner-group --build "$PKG" "$DEB"
cp "$WORK/imgconverter.desktop" "$OUT/"

# Try both on a test picture, then open the window under Xvfb for a screenshot.
mkdir -p "$WORK/in"
python3 -c "import sys; from PIL import Image; Image.new('RGB', (64, 48), (200, 40, 40)).save(sys.argv[1], quality=90)" \
    "$WORK/in/red.jpg"
deactivate
"$BIN" -i "$WORK/in" -o "$WORK/from-binary" -f webp
test -s "$WORK/from-binary/red.webp"
apt-get install -y -q "$DEB"
imgconverter -i "$WORK/in" -o "$WORK/from-deb" -f png
test -s "$WORK/from-deb/red.png"
echo "converted a test picture with the binary and with the installed .deb"

# screenshot <png> <command...>: start the window under Xvfb and take a picture of it.
screenshot() {
    local png=$1; shift
    Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
    local xvfb=$!
    sleep 3
    DISPLAY=:99 "$@" > "$WORK/window.log" 2>&1 &
    local app=$!
    sleep 30
    if ! kill -0 "$app" 2>/dev/null; then
        echo "the window closed by itself:"; cat "$WORK/window.log"; kill "$xvfb"; return 1
    fi
    "$WORK/venv/bin/python3" -c "import sys; from PIL import ImageGrab; ImageGrab.grab(xdisplay=':99').save(sys.argv[1])" "$png"
    kill "$app" "$xvfb"
    wait "$app" "$xvfb" 2>/dev/null || true
}
screenshot "$OUT/linux-window.png" imgconverter "$WORK/in/red.jpg"
apt-get remove -y -q imgconverter

# The Flatpak, around the same binary, on Flathub's freedesktop runtime.
APP_ID=io.github.SysAdminDoc.ImgConverter
# Debian 12's own flatpak-builder (1.2) runs appstream-compose, which the SDK no longer has.
apt-get install -y -q --no-install-recommends flatpak
apt-get install -y -q --no-install-recommends -t bookworm-backports flatpak-builder
flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
FLATPAK_RUNTIME=$(sed -n "s/^runtime-version: '\(.*\)'$/\1/p" "packaging/linux/$APP_ID.yml")
flatpak install -y --noninteractive flathub "org.freedesktop.Platform//$FLATPAK_RUNTIME" "org.freedesktop.Sdk//$FLATPAK_RUNTIME"
flatpak-builder --repo="$WORK/repo" --force-clean --disable-rofiles-fuse "$WORK/flatpak" "packaging/linux/$APP_ID.yml"
FLATPAK=$OUT/ImgConverter-$VERSION-x86_64.flatpak
flatpak build-bundle "$WORK/repo" "$FLATPAK" "$APP_ID"
flatpak install -y --noninteractive --bundle "$FLATPAK"
# The Flatpak sees only the home folder, so it tries a picture from there.
mkdir -p "$HOME/flatpak-test"
cp "$WORK/in/red.jpg" "$HOME/flatpak-test/"
flatpak run "$APP_ID" -i "$HOME/flatpak-test" -o "$HOME/flatpak-test/out" -f avif
test -s "$HOME/flatpak-test/out/red.avif"
echo "converted a test picture with the Flatpak"
screenshot "$OUT/flatpak-window.png" dbus-run-session -- flatpak run "$APP_ID" "$HOME/flatpak-test/red.jpg"
flatpak uninstall -y --noninteractive "$APP_ID"

ls -l "$OUT"
