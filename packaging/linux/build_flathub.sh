#!/usr/bin/env bash
# Build ImgConverter's Flatpak from source the way Flathub does, then try and lint it.
#
#   bash packaging/linux/build_flathub.sh [<url to send results to>]
#
# build_in_vm.py --flathub runs this as root in a throwaway Debian 12 guest.
# Flathub's own builder, org.flatpak.Builder, fetches every source
# flathub/io.github.SysAdminDoc.ImgConverter.json pins and builds them on KDE's
# runtime with Riverbank's PyQt base app, with the flags Flathub's build uses.
# The app then converts a JPEG and a HEIC and opens its window under Xvfb, and
# Flathub's linter checks the metainfo, the manifest and the built repo.
# Results go to dist/linux/flathub-*. It installs packages, so run it only on
# a machine that's meant for it.
set -euo pipefail

SEND_TO=${1:-}
# cloud-init runs this without HOME or a login session, and flatpak needs
# both a home and a runtime directory: flatpak build keeps its instances there.
export HOME=${HOME:-$(getent passwd "$(id -un)" | cut -d: -f6)}
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
mkdir -p -m 0700 "$XDG_RUNTIME_DIR"
SRC=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$SRC/dist/linux
APP_ID=io.github.SysAdminDoc.ImgConverter
# The linter runs in org.flatpak.Builder's sandbox, which sees the host but
# never /root, so everything it reads lives under /srv.
TREE=/srv/imgconverter
WORK=/srv/imgconverter-flathub
MANIFEST=$TREE/packaging/linux/flathub/$APP_ID.json
mkdir -p "$OUT"

# Send back whatever was made, also when a later step fails.
send_results() {
    local status=$?
    if [ -n "$SEND_TO" ]; then
        for file in "$OUT"/flathub-*; do
            [ -f "$file" ] && curl -fsS --retry 3 -T "$file" "$SEND_TO/out/$(basename "$file")" || true
        done
    fi
    exit "$status"
}
trap send_results EXIT

# build_in_vm.py gives this guest a second disk that keeps /var/lib/flatpak
# between runs, so the runtimes and SDKs download once.
if [ -b /dev/vdb ]; then
    blkid /dev/vdb > /dev/null || mkfs.ext4 -q -L flatpak /dev/vdb
    mkdir -p /var/lib/flatpak
    mount /dev/vdb /var/lib/flatpak
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends flatpak ostree dbus xvfb xauth python3-pil curl
flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
# A download from Flathub's CDN can stall without an error, and flatpak waits
# for it forever. Give each install 30 minutes and try it three times; flatpak
# keeps what it already fetched.
flatpak_install() {
    local attempt
    for attempt in 1 2 3; do
        timeout 1800 flatpak install -y --noninteractive "$@" && return 0
        echo "flatpak install $* stopped (attempt $attempt)"
    done
    return 1
}

rm -rf "$TREE" "$WORK"
mkdir -p "$WORK"
cp -a "$SRC" "$TREE"
# Flathub's linter, on everything it checks a submission for. Each report is
# kept, and the run fails at the end if any of them found a problem. The
# metainfo goes first, so a failed build can't hide its result.
flatpak_install flathub org.flatpak.Builder
lint_status=0
lint() {
    local report=$OUT/flathub-lint-$1.txt
    if flatpak run --command=flatpak-builder-lint org.flatpak.Builder "$@" > "$report" 2>&1; then
        echo "flatpak-builder-lint $1 passed"
    else
        echo "flatpak-builder-lint $1 found problems:"
        lint_status=1
    fi
    cat "$report"
}
lint appstream "$TREE/packaging/linux/$APP_ID.metainfo.xml"

# The runtime, SDK and base app the manifest names, fetched here so a stall is retried.
read -r RUNTIME BASE < <(python3 -c 'import json, sys; m = json.load(open(sys.argv[1]))
print(m["runtime-version"], m["base-version"])' "$MANIFEST")
flatpak_install flathub "org.kde.Platform//$RUNTIME" "org.kde.Sdk//$RUNTIME" "com.riverbankcomputing.PyQt.BaseApp//$BASE"
# --sandbox refuses any source outside the manifest's folder, and the app's
# source is the whole tree, so build from a copy at the top of the tree with
# its relative paths rebased.
BUILD_MANIFEST=$TREE/$APP_ID.json
python3 - "$MANIFEST" "$BUILD_MANIFEST" <<'EOF'
import json, os, sys

src, dst = sys.argv[1:]
base = os.path.relpath(os.path.dirname(src), os.path.dirname(dst))


def rebase(path):
    return os.path.normpath(os.path.join(base, path))


def rebase_modules(modules):
    for i, module in enumerate(modules):
        if isinstance(module, str):
            modules[i] = rebase(module)
            continue
        sources = module.get("sources", [])
        for j, source in enumerate(sources):
            if isinstance(source, str):
                sources[j] = rebase(source)
                continue
            if "path" in source:
                source["path"] = rebase(source["path"])
            if "paths" in source:
                source["paths"] = [rebase(path) for path in source["paths"]]
        rebase_modules(module.get("modules", []))


manifest = json.load(open(src))
rebase_modules(manifest["modules"])
json.dump(manifest, open(dst, "w"), indent=4)
EOF
# Build with the flatpak-builder in org.flatpak.Builder, as Flathub does:
# Debian 12's is too old for --compose-url-policy, and its appstream (0.16)
# composes a catalog without the metainfo's <developer>. From inside its
# sandbox, flatpak-builder runs the host's flatpak through flatpak-session-helper
# on the session bus, and installs what it needs where the runtimes already are.
dbus-run-session -- flatpak run --env=FLATPAK_BINARY="$(command -v flatpak)" org.flatpak.Builder \
    --sandbox --force-clean --disable-rofiles-fuse --system --install-deps-from=flathub \
    --override-source-date-epoch 1321009871 \
    --mirror-screenshots-url=https://dl.flathub.org/media --compose-url-policy=full \
    --state-dir="$WORK/state" --repo="$WORK/repo" "$WORK/build" "$BUILD_MANIFEST"
# Flathub keeps the mirrored screenshots in their own ref, and the linter looks for it.
ostree commit --repo="$WORK/repo" --canonical-permissions --branch="screenshots/$(flatpak --default-arch)" \
    "$WORK/build/files/share/app-info/media"
flatpak build-bundle "$WORK/repo" "$WORK/app.flatpak" "$APP_ID"
flatpak install -y --noninteractive --bundle "$WORK/app.flatpak"

# The app keeps a report of every crash, and a crash in the window check below
# would only show as an error dialog in the screenshot.
crashes=$HOME/.cache/imgconverter/crashes
rm -rf "$crashes"
# The app must load its own libheif, not the runtime's older one.
flatpak run --command=python3 "$APP_ID" -c 'import pillow_heif; print(pillow_heif.libheif_info())' \
    | tee "$OUT/flathub-libheif.txt"
mkdir -p "$HOME/flathub-test/in"
python3 -c "import sys; from PIL import Image; Image.new('RGB', (64, 48), (200, 40, 40)).save(sys.argv[1], quality=90)" \
    "$HOME/flathub-test/in/red.jpg"
cp "$TREE/tests/data/iphone13pro-hdr.heic" "$HOME/flathub-test/in/"
for format in png webp avif; do
    flatpak run "$APP_ID" -i "$HOME/flathub-test/in" -o "$HOME/flathub-test/$format" -f "$format" \
        | tee -a "$OUT/flathub-convert.txt"
    test -s "$HOME/flathub-test/$format/red.$format"
    test -s "$HOME/flathub-test/$format/iphone13pro-hdr.$format"
done
echo "the Flatpak built from source converted a JPEG and a HEIC to PNG, WebP and AVIF"
# The optional formats, which need add-ons the manifest builds.
mkdir -p "$HOME/flathub-test/optional"
python3 "$TREE/packaging/linux/tiny_dng.py" "$HOME/flathub-test/optional/camera.dng"
cp "$TREE/tests/data/gimp-64x64.xcf" "$HOME/flathub-test/optional/"
printf '%s\n' '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="48">' \
    '<rect width="64" height="48" fill="#3a7"/><circle cx="32" cy="24" r="16" fill="#fc0"/></svg>' \
    > "$HOME/flathub-test/optional/shapes.svg"
flatpak run "$APP_ID" -i "$HOME/flathub-test/in/red.jpg" -o "$HOME/flathub-test/jxl" -f jxl | tee -a "$OUT/flathub-convert.txt"
cp "$HOME/flathub-test/jxl/red.jxl" "$HOME/flathub-test/optional/"
flatpak run "$APP_ID" -i "$HOME/flathub-test/optional" -o "$HOME/flathub-test/optional-png" -f png \
    | tee "$HOME/flathub-test/optional.txt" | tee -a "$OUT/flathub-convert.txt"
if grep -Eq "needs? an add-on" "$HOME/flathub-test/optional.txt"; then
    echo "the Flatpak built from source is missing an add-on"
    exit 1
fi
for name in camera gimp-64x64 shapes red; do
    test -s "$HOME/flathub-test/optional-png/$name.png"
done
echo "the Flatpak built from source converted a camera RAW, a GIMP file, an SVG and a JPEG XL"
PYTHON=python3 bash "$TREE/packaging/linux/screenshot.sh" "$OUT/flathub-window.png" \
    dbus-run-session -- flatpak run "$APP_ID" "$HOME/flathub-test/in/red.jpg"
if [ -n "$(ls -A "$crashes" 2> /dev/null)" ]; then
    for report in "$crashes"/*; do
        cp "$report" "$OUT/flathub-crash-$(basename "$report")"
    done
    echo "the Flatpak built from source crashed: see dist/linux/flathub-crash-*"
    exit 1
fi
flatpak uninstall -y --noninteractive "$APP_ID"

lint manifest "$MANIFEST"
lint repo "$WORK/repo"
exit "$lint_status"
