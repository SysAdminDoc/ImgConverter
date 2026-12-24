#!/usr/bin/env bash
# Try the binary and .deb that build.sh made on another distro.
#
#   bash packaging/linux/try_packages.sh <url of the build host> <name>
#
# build_in_vm.py --try-on runs this as root in a fresh cloud guest of that
# distro. It fetches both from the host, installs the .deb with apt (so its
# Depends are checked against that distro's own packages), converts a test
# picture with each and screenshots the window. What it makes goes back to
# the host's dist/linux/ as <name>-<file>.
set -euo pipefail

SEND_TO=$1
NAME=$2
export HOME=${HOME:-$(getent passwd "$(id -un)" | cut -d: -f6)}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(mktemp -d)
OUT=$WORK/out
mkdir -p "$OUT" "$WORK/in"

send_results() {
    local status=$?
    for file in "$OUT"/*; do
        [ -f "$file" ] && curl -fsS --retry 3 -T "$file" "$SEND_TO/out/$NAME-$(basename "$file")" || true
    done
    exit "$status"
}
trap send_results EXIT

# In a subshell, because /etc/os-release sets NAME too.
# shellcheck disable=SC1091
echo "trying the Linux build on $(. /etc/os-release && echo "$PRETTY_NAME"), $(ldd --version | head -1)"
# A fresh Ubuntu guest starts its daily apt jobs at first boot, and they hold apt's lock.
systemctl stop apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service \
    unattended-upgrades.service 2>/dev/null || true
export DEBIAN_FRONTEND=noninteractive
APT=(apt-get -q -y -o DPkg::Lock::Timeout=600)
"${APT[@]}" update
"${APT[@]}" install --no-install-recommends curl xvfb xauth python3-pil
for file in ImgConverter-Linux-x86_64 imgconverter.deb; do
    curl -fsS --retry 3 -o "$WORK/$file" "$SEND_TO/dist/$file"
done
chmod +x "$WORK/ImgConverter-Linux-x86_64"
python3 -c "import sys; from PIL import Image; Image.new('RGB', (64, 48), (200, 40, 40)).save(sys.argv[1], quality=90)" \
    "$WORK/in/red.jpg"

"$WORK/ImgConverter-Linux-x86_64" -i "$WORK/in" -o "$WORK/from-binary" -f webp
test -s "$WORK/from-binary/red.webp"
"${APT[@]}" install "$WORK/imgconverter.deb"
imgconverter -i "$WORK/in" -o "$WORK/from-deb" -f png
test -s "$WORK/from-deb/red.png"
echo "converted a test picture with the binary and with the installed .deb"
bash "$SRC/packaging/linux/screenshot.sh" "$OUT/window.png" imgconverter "$WORK/in/red.jpg"
