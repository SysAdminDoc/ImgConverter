#!/usr/bin/env bash
# Checks the Linux builds in dist/linux after build_linux.sh: converts a picture
# with the one-file binary, installs the .deb and converts with it, and with
# --flatpak installs the bundle, starts it under Xvfb and saves a screenshot to
# dist/linux/flatpak-window.png. Needs sudo for the .deb and xvfb for --flatpak.
set -euo pipefail
cd "$(dirname "$0")/../.."

flatpak=0
[ "${1:-}" = "--flatpak" ] && flatpak=1
out=dist/linux
py=build/linux/venv/bin/python
work=build/linux/smoke
rm -rf "$work"
mkdir -p "$work/out-bin" "$work/out-deb"
"$py" -c "import sys; from PIL import Image; Image.new('RGB', (320, 200), (40, 120, 200)).save(sys.argv[1])" "$work/test.png"

check() {  # check <folder> <Pillow format>
    "$py" -c "
import sys
from pathlib import Path
from PIL import Image
files = list(Path(sys.argv[1]).iterdir())
assert len(files) == 1, files
with Image.open(files[0]) as im:
    assert (im.format, im.size) == (sys.argv[2], (320, 200)), (im.format, im.size)
print('[smoke] wrote', files[0], im.format, im.size)
" "$1" "$2"
}

"$out/ImgConverter" --files "$work/test.png" --format webp --output "$work/out-bin"
check "$work/out-bin" WEBP

sudo apt-get install -y -q "./$(ls "$out"/imgconverter_*_amd64.deb)"
imgconverter --files "$work/test.png" --format avif --output "$work/out-deb"
check "$work/out-deb" AVIF

if [ "$flatpak" = 1 ]; then
    flatpak --user install -y --noninteractive "$(ls "$out"/ImgConverter-*.flatpak)"
    Xvfb :99 -screen 0 1400x900x24 -nolisten tcp &
    xvfb=$!
    trap 'kill "$xvfb" 2>/dev/null || true' EXIT
    sleep 2
    DISPLAY=:99 flatpak run io.github.SysAdminDoc.ImgConverter > "$work/flatpak-run.log" 2>&1 &
    app=$!
    # The one-file binary unpacks itself first, so give the window time to draw.
    for _ in $(seq 1 60); do
        sleep 2
        if "$py" -c "
import sys
from PIL import ImageGrab
shot = ImageGrab.grab(xdisplay=':99')
colors = shot.getcolors(1 << 20)
sys.exit(0 if colors is None or len(colors) > 50 else 1)
"; then
            break
        fi
    done
    sleep 3
    "$py" -c "import sys; from PIL import ImageGrab; ImageGrab.grab(xdisplay=':99').save(sys.argv[1])" "$out/flatpak-window.png"
    kill "$app" 2>/dev/null || true
    flatpak kill io.github.SysAdminDoc.ImgConverter 2>/dev/null || true
    "$py" -c "
import sys
from PIL import Image
colors = Image.open(sys.argv[1]).getcolors(1 << 20)
assert colors is None or len(colors) > 50, 'the window never drew'
print('[smoke] flatpak window captured to', sys.argv[1])
" "$out/flatpak-window.png"
fi
echo "[smoke] all Linux checks passed"
