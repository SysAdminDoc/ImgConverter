#!/usr/bin/env bash
# Start a window under Xvfb and save a picture of it once it has drawn.
#
#   bash packaging/linux/screenshot.sh <png> <command...>
#
# Needs Xvfb and a Python with Pillow ($PYTHON, python3 by default). Fails if
# the window closes by itself, and prints what it wrote.
set -euo pipefail

png=$1
shift
log=$(mktemp)
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
xvfb=$!
sleep 3
DISPLAY=:99 "$@" > "$log" 2>&1 &
app=$!
# The one-file binary unpacks itself before the window appears.
sleep 30
if ! kill -0 "$app" 2>/dev/null; then
    echo "the window closed by itself:"
    cat "$log"
    kill "$xvfb"
    exit 1
fi
"${PYTHON:-python3}" -c "import sys; from PIL import ImageGrab; ImageGrab.grab(xdisplay=':99').save(sys.argv[1])" "$png"
kill "$app" "$xvfb"
wait "$app" "$xvfb" 2>/dev/null || true
