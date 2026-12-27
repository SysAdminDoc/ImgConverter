# ImgConverter

Universal image batch converter with a modern, local-first GUI. Scans directories recursively and converts JPEG, PNG, HEIC/HEIF, AVIF, WebP, TIFF, BMP, JPEG 2000, ICO/CUR, GIF, JPEG XL, Camera RAW, QOI, SVG, PDF, PSD, FITS, OpenEXR, DPX/Cineon and GIMP XCF files to JPEG, PNG, WebP, AVIF, TIFF, JPEG XL or HTJ2K with full metadata preservation.

![Version](https://img.shields.io/badge/Version-3.9.3-blue)
![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-blue)

**Free here, paid in other converters:**

- Watch folders that convert new files as they arrive
- A full command line for scripts and scheduled jobs
- "Convert with ImgConverter" in the first level of the Windows 11 right-click menu
- HEIC and HEIF without Microsoft's paid HEVC Video Extensions
- Google Takeout repair: dates, places and descriptions from the `.supplemental-metadata.json` files go back into the photos

**Official downloads:** only at https://github.com/SysAdminDoc/ImgConverter/releases. Other sites offering ImgConverter downloads are not this project.

<p align="center">
  <a href="https://ko-fi.com/X8K126YVER">
    <img height="42" src="https://storage.ko-fi.com/cdn/kofi2.png?v=3" alt="Buy me a coffee on Ko-fi" />
  </a>
</p>

<p align="center">
  <sub><em>If this project helps you, a coffee helps me keep working on it.</em></sub>
</p>


![Screenshot](screenshot.png)

## Why ImgConverter?

Most image converters get the details wrong — they strip metadata, mangle colors by dropping ICC profiles, or use lossy 4:2:0 chroma subsampling by default. ImgConverter is built on research into what existing tools do poorly:

| Problem | Other Tools | ImgConverter |
|---|---|---|
| **Color accuracy** | ImageMagick strips ICC profiles with `-strip`, causing Display P3 → sRGB color shift | Passes ICC profiles through to output — colors stay accurate |
| **Chroma subsampling** | Most default to 4:2:0 (halves color resolution) | Uses 4:4:4 — full color fidelity |
| **Format selection** | Force you to pick JPEG or PNG for everything | Auto-detects: JPEG for photos, PNG only when transparency exists |
| **Metadata** | Online converters and many CLI tools strip EXIF/GPS/timestamps | Preserves EXIF, ICC, and XMP data by default |
| **Performance** | Single-threaded or limited concurrency | Parallel conversion with configurable worker count (up to 32) |
| **Format coverage** | Most only handle HEIC or one format at a time | 20 input format families from a single tool |
| **Privacy** | Free online converters upload your images to remote servers — FBI/IC3 warned (March 2025) some install ransomware or scrape EXIF GPS data | Runs entirely offline. Your files never leave your machine. The only request it can make is a daily update check on the Tools page, which is off unless you turn it on |

## Supported Input Formats

| Format | Extensions | Decoder | Availability |
|---|---|---|---|
| JPEG | `.jpg` `.jpeg` `.jpe` `.jfif` | Pillow | Required |
| PNG | `.png` | Pillow | Required |
| HEIC/HEIF | `.heic` `.heif` `.hif` | pillow-heif | Required |
| AVIF | `.avif` | pillow-heif | Required |
| WebP | `.webp` | Pillow | Required |
| TIFF | `.tif` `.tiff` | Pillow | Required |
| BMP | `.bmp` | Pillow | Required |
| JPEG 2000 | `.jp2` `.j2k` `.jpx` `.j2c` `.jpc` (HTJ2K too) | Pillow | Required |
| ICO/CUR | `.ico` `.cur` | Pillow | Required |
| GIF | `.gif` | Pillow | Required |
| JPEG XL | `.jxl` | pillow-jxl-plugin | Optional |
| Camera RAW | `.cr2` `.cr3` `.nef` `.arw` `.dng` `.orf` `.rw2` `.raf` (Apple ProRAW with its own tone curve) | rawpy/libraw | Optional |
| QOI | `.qoi` | Pillow | Required |
| Photoshop | `.psd` (the flattened image Photoshop saved, without layers) | Pillow | Required |
| FITS | `.fits` `.fit` `.fts` (stretched from darkest to brightest value) | Pillow | Required |
| OpenEXR | `.exr` (tone-mapped to 8-bit sRGB) | OpenImageIO | Optional |
| DPX/Cineon | `.dpx` `.cin` (log scans are turned back to linear light first) | OpenImageIO | Optional |
| GIMP | `.xcf` (the flattened image) | gimpformats | Optional |
| SVG | `.svg` `.svgz` | resvg-py | Optional |
| PDF | `.pdf` (each page becomes its own picture, `<name>-p<n>`) | pypdfium2 | Optional |

**Output formats:** JPEG, PNG, WebP, AVIF, TIFF, JPEG XL, and HTJ2K (High-Throughput JPEG 2000) when `imagecodecs` is installed. HTJ2K comes out as a bare `.j2c` codestream, the form DICOM and cinema pipelines take. Quality 100 makes it lossless. It has nowhere to keep EXIF, XMP or a color profile, so colors are converted to sRGB and the rest is left out.

**Optional tools:**

| Tool | Purpose | Install |
|---|---|---|
| `pillow-jxl-plugin` | JPEG XL input + output. No Python 3.15 wheel yet, so `.[jxl]` and `.[all]` leave it out there and installing it by hand needs Rust | `pip install pillow-jxl-plugin` |
| `rawpy` | Camera RAW | `pip install rawpy` |
| `exiftool` 13.68 or newer | Recovers MakerNotes / GPS sub-IFDs / IPTC / sidecar XMP that Pillow drops silently. Older versions aren't used, because 13.20 to 13.67 can run code hidden in a photo's tags | [exiftool.org](https://exiftool.org/) |
| `watchdog` | Lower-latency filesystem events for `--watch` mode; polling remains the fallback | `pip install watchdog` |
| `c2pa-python` | Native C2PA manifest verification before falling back to `c2patool` | `pip install c2pa-python` |
| `ssimulacra2` | SSIMULACRA2 perceptual quality metric for `--target-ssimulacra2` | `pip install ssimulacra2` |
| `ImageHash` | Find similar images, `--dedup-warn` and `--dedup-skip` | `pip install ImageHash` |
| `imagecodecs` | Jpegli JPEG encoder for `--jpegli`, and HTJ2K output. Needs Python 3.12 or newer | `pip install imagecodecs` |
| `resvg-py` | SVG input, transparency kept | `pip install resvg-py` |
| `pypdfium2` | PDF input, one picture per page | `pip install pypdfium2` |
| `OpenImageIO` | OpenEXR and DPX/Cineon input | `pip install OpenImageIO` |
| `gimpformats` | GIMP XCF input | `pip install gimpformats` |

Run `imgconverter --install-deps` to install all required + optional Python packages, or `pip install -r requirements.txt`. If a format-specific decoder is missing, that family is skipped and the app logs which are unavailable. A scan also says how many files it left out and what to install for them. `exiftool` is detected automatically when present on `PATH`; pass `--no-exiftool` to disable the tag-copy pass. It needs version 13.68 or newer. With an older one, metadata is copied without it and each file says why.

## Features

- **Persistent five-page workspace** — Convert, History, Watch folders, Plugins, and Tools are always one click away from the local-only navigation rail
- **First-class operations pages** — inspect redacted batch history, run watch profiles, review exact-hash plugin trust, and manage local utilities without leaving the main window
- **Command search and sticky actions** — "Search commands" finds every action with disabled-state explanations while scan, convert, and output actions remain anchored at the bottom of the workspace
- **Batch editing layer** — per-image adjustments (brightness, contrast, saturation, sharpness, blur, hue), tonal toggles (grayscale, sepia, invert), effects (vignette, film grain, color tint), a solid border, one-shot look presets (`--adjust-preset vivid|muted|bw|vintage|cold|warm`), and social-media size presets (`--social instagram-post`, …). Applied across the whole batch, alpha-preserving, and stackable with resize/canvas/watermark
- **GUI editing controls** — the Advanced options > Batch edits group exposes the same 16 adjustment, effect, border, look-preset, and social-canvas controls as the CLI, with the recipe persisted between launches
- **Quality targets in the window.** Advanced options has Target KB, Target PSNR and Target SSIMULACRA2 (one at a time) and can score each output against its original after saving. **Export report** saves a batch as CSV or as the same JSON that `--report` writes, and **Scan** shows what a batch would convert without writing anything.
- **Before and after compare.** Double-click a file in the scan table (or right-click it) to see the original and the converted result split by a divider you drag. Scrolling zooms both sides together, and moving the quality slider re-encodes the preview with both file sizes shown.
- **Auto format detection** — JPEG for photos, PNG when alpha channel is present
- **13+ input formats** — JPEG, PNG, HEIC, AVIF, WebP, JXL, RAW, TIFF, BMP, JP2, QOI, ICO, GIF
- **Cross-format conversion** — convert between any formats (JPEG to WebP, PNG to JPEG, etc.); same-format no-ops auto-skipped
- **AVIF output** — next-gen AV1 codec via Pillow's native encoder, best compression ratio
- **JPEG XL output** through pillow-jxl-plugin. A JPEG you don't resize or edit is repacked without loss, and converting that file back to JPEG gives back the same JPEG. Quality 100 is lossless for other sources. Safari 17+, Chrome 155+ and Firefox 158+ show JPEG XL by default
- **CSV export** — structured conversion report with per-file status, sizes, timing, and warnings
- **Versioned performance evidence** — JSON reports and support bundles carry a stable evidence schema with format/backend, dimensions, byte counts, elapsed time, warnings, native-codec inventory, and an explicitly optional Python allocation sample
- **Persistent batch history** — completed GUI and CLI batches append a redacted local summary with counts, byte deltas, options, and report/support-bundle pointers
- **Resume after a crash or Stop.** Every batch notes how far each file got. When the app reopens after a crash, or a batch was stopped, a bar offers to convert the files that are left, with the settings the batch started with. On the command line, `--resume` does the same. Files already done aren't converted twice.
- **CLI mode** — headless conversion via `--input` flag with full feature parity (all GUI options exposed as flags)
- **Plugin trust manager** — GUI inventory for trusted, changed, missing, and untrusted file or package entry-point plugins without executing them; v1 API and network/storage declarations are reviewed alongside the hash
- **In-place conversion**: convert next to the original, then move the original to the Recycle Bin
- **Safe writes**: every output is written to a temp file and fully decoded before it gets its real name. Nothing is ever overwritten; a taken name gets a number
- **Output validation** — verifies file exists, size > 0, and passes integrity check before accepting
- **Disk space pre-check** — blocks conversion if estimated output exceeds available space, warns at 80%
- **Strip metadata** — option to remove all EXIF/ICC/XMP from output files
- **Auto-open output folder** — automatically opens the output folder when conversion finishes
- **File count in title bar** — shows file count after scan, progress during conversion, summary when done
- **Resize upscaling guard** — warns when image is already smaller than the resize target
- **Conversion presets** — Web Optimized, Archive Quality, Mobile Friendly, Print/TIFF one-click presets
- **Premium workflow workspace** — a clear Source → Output recipe → Activity and Batch summary layout keeps the next action visible and the activity log supporting, not dominant
- **Responsive composition** — two-pane layout on wide screens, stacked source/summary flow on compact windows, and reachable expert controls from 760×560 through 4K+
- **Contextual batch summary** — purposeful empty, scanning, ready, converting, stopped, partial-failure, failed, and complete states with dynamic “Convert N images” copy
- **Professional product identity** — a distinctive image-to-arrow app mark stays legible from the 16px taskbar glyph through the packaged executable, alongside consistent theme-aware action icons
- **Focused management surfaces** — history, watch automation, plugin trust, tools, duplicate review, commands, and file-manager integration share clear hierarchy, status feedback, and actionable empty states
- **True collapsed advanced controls** — input-family filters and advanced output controls stay out of the primary Source → Recipe path until expanded
- **Smart option visibility** — format-specific controls auto-show/hide based on output format
- **Dark title bar** — native dark title bar on Windows 10/11 matching Catppuccin theme
- **Conversion speed stats** — elapsed time + files/sec displayed in status bar during conversion
- **Log context menu** — right-click for Copy Selection, Copy All, Open File Location
- **Source/output overlap guard** — prevents output directory from overwriting source files
- **Right-click to convert**: `--register-shell` (or Tools in the window) adds Convert with ImgConverter to the Explorer menu for images and folders. On Windows 11 it shows up right away, without opening Show more options. That part installs a tiny signed package, and Windows asks once for permission to trust its certificate. The key that signed it was thrown away when the app was built.
- **Drag & drop and paste**: drop folders or image files onto the window, or paste files copied in Explorer. A pasted picture is saved to Pictures unless you pick another output folder
- **Format filter** — per-family checkboxes to include or exclude input formats from scanning
- **Skip existing** — resume interrupted batches by skipping files where output already exists
- **EXIF auto-rotate** — applies orientation from EXIF metadata before saving (prevents double-rotation)
- **Image resize** — Max Dimension (px) or Scale (%) with LANCZOS resampling
- **Filename prefix/suffix** — prepend or append text to output filenames
- **Progressive JPEG** — optional progressive encoding for web-optimized output
- **Lossless WebP** — optional lossless mode when WebP is selected as output
- **JPEG chroma subsampling** — toggle between 4:4:4 (default, max fidelity) and 4:2:0 (smaller files). With a size or SSIMULACRA2 target, a JPEG that scores below 60 is also tried at 4:2:0 and the better result is kept
- **sRGB color conversion** — convert embedded ICC profiles (Display P3, Adobe RGB, etc.) to sRGB
- **TIFF compression** — None, LZW, or Deflate when TIFF output is selected
- **PNG compression level** — adjustable 1–9 for PNG output (default 6)
- **Recent directories** — dropdown of last 10 source directories for quick re-access
- **Metadata preservation** — EXIF, ICC color profiles, XMP, and PNG text such as AI image prompts, ComfyUI workflows and comments. PNG text is kept as it's stored when the output is PNG. Other formats can't hold it, and the log says so.
- **Parallel conversion** — 1–32 workers via ThreadPoolExecutor
- **Recursive scanning** — processes entire directory trees
- **Folder structure preservation** — mirrors source layout in output (optional)
- **Quality control** — adjustable slider (50–100) for JPEG/WebP/AVIF
- **Scan breakdown** — shows count per format family after scanning
- **Live stats** — files found, total size, converted, skipped, failed, space saved
- **Progress ETA** — shows current filename and estimated time remaining
- **Completion notification** — system tray balloon + notification sound when batch finishes
- **Embedded log** — per-file results with timing and size delta, export to file or clear
- **Cancel support** — stop mid-conversion without corrupting output
- **Settings persistence** — remembers all settings including format filter state across sessions
- **Catppuccin Mocha dark theme** — including dark scrollbars and dark title bar
- **Accessible interaction states** — visible focus, hover, pressed, selected, checked, disabled, validation, progress, and semantic status treatments across the full GUI
- **Cross-platform** — native file manager integration on Windows, macOS, and Linux

## Installation

On Windows, `ImgConverter-Setup-<version>.exe` from a release installs for your account only, so it never asks for an administrator. It adds a Start menu entry and puts ImgConverter under "Open with" for every format it reads. Opening a picture that way (or dropping files on the app icon) starts the window with that batch ready. The installer can also add the right-click menu, and its uninstaller takes all of that away again. The plain `ImgConverter.exe` still runs without installing.

On Linux, install the `.deb` with `sudo apt install ./imgconverter_<version>_amd64.deb` or the Flatpak bundle with `flatpak install --user ImgConverter-<version>-x86_64.flatpak`. Either one adds a menu entry and puts ImgConverter under "Open with" for the formats it reads. The one-file `ImgConverter-Linux-x86_64` binary runs without installing. The binary and the `.deb` need glibc 2.34 or newer, which Ubuntu 22.04, Debian 12, Fedora 35, RHEL 9 and later have; the Flatpak runs wherever Flatpak does. [packaging/installers/README.md](packaging/installers/README.md) explains how they're built.

From source:

```bash
git clone https://github.com/SysAdminDoc/ImgConverter.git
cd ImgConverter
python -m pip install -r requirements.txt
python imgconverter.py
```

Dependencies are explicit and are not installed silently at startup. Run `python imgconverter.py --install-deps` if you want ImgConverter to install or upgrade its required and optional Python packages for you.

To run the tests from a checkout:

```bash
python -m pip install -e .[all,dev]
python -m pytest
```

That runs about 980 tests, the window tests included, in a few minutes. Set `QT_QPA_PLATFORM=offscreen` to keep their windows off your screen; on Windows set `QT_QPA_FONTDIR=C:\Windows\Fonts` with it, or text measures as zero width. With ExifTool 13.68 or newer on `PATH`, the metadata tests that need it run instead of skipping. Tests that need pyvips, jpegtran or jpegoptim skip when those aren't installed.

GitHub release binaries are unsigned until platform signing infrastructure is available. Each release includes `SHA256SUMS`, per-binary `.sha256`, `.dependencies.txt`, `.sbom.json`, and `.provenance.json` files so downloads can be verified before use.

Before publishing a local release candidate, run `python packaging/release_gate.py`. The gate uses a temporary virtual environment with the runtime, all optional, and development packages, runs the full suite, runs it again in a second environment with every package in `DEP_FLOORS` at its declared minimum and opens the window there, builds the unsigned PyInstaller artifact, smoke-tests `--version`, `--format-matrix`, `--backend-info`, and a representative conversion, then writes `dist/release-gate/release-manifest.json`, `SHA256SUMS`, dependency/SBOM/provenance evidence, and step logs. The suite also has to pass on the oldest and newest Python the package claims, so pass those interpreters too: `python packaging/release_gate.py --test-python <python3.11> --test-python <python3.15>`. Run the gate itself from Python 3.14: it refuses to build the exe on 3.15 until a PyInstaller release puts `python3t.dll` in it. The gate fails when either end wasn't tested, and the manifest lists every version it ran on. Its temporary environment and build directories are removed automatically.

## Usage

1. In **Source**, choose or drag in a folder (or individual images) and confirm the output folder
2. In **Output recipe**, choose the format, quality, metadata policy, and optional preset
3. Select **Scan source** to review matching files and estimated output details
4. Select the contextual **Convert N images** action in the anchored action dock
5. Expand **Advanced options** or **Input format filters** only when the workflow needs them; output defaults to `source/converted/`

Toggle **"Convert in place after verified output"** to save output next to each source file. Once an output is written and checked, its original moves to the Recycle Bin. An original stays put when not every page or frame was written, or when it can't be moved to the Recycle Bin, and the summary says so.

After the batch, **Undo** puts the originals back and moves the new files to the Recycle Bin instead. The offer stands until the next batch starts. In-place mode is off again the next time you open the app.

### GUI localization

ImgConverter speaks English and Spanish (`es`). A new language only shows up once at least 95% of its text is translated. When a finished catalog matches the operating-system language, the GUI uses it. Pick a language at the bottom of the navigation rail or in **Tools → Preferences** to keep it for the next launch, or start with `python imgconverter.py --locale <code>`.

Translation sources live in `translations/`. After changing translatable `self.tr()` strings, run `python tools/localize.py --extract --compile`. It updates the `.ts` source, compiles the `.qm` catalog and writes each language's done count to `translations/catalogs.json`, which decides what the picker offers.

Enable **"Skip files that already have output"** to resume interrupted batches without re-converting.

The collapsible Activity panel shows per-file results with size before/after and conversion time. Activity can be exported to text, CSV, or a redacted diagnostics bundle. Completed batches are also recorded in Batch History without source images or full private paths. CSV and JSON reports include metadata/provenance presence checks for EXIF, ICC, XMP, IPTC, MakerNotes, and C2PA; warnings call out fields that were detected before conversion but missing afterward. Versioned JSON evidence records use redacted paths and can include dimensions, byte counts, backend/format, elapsed time, warnings, and an opt-in Python allocation peak; native codec versions are included without telemetry. Diagnostics bundles include app/platform/dependency/tool details and recent redacted activity, but never include source images.

## CLI Usage

Run ImgConverter from the command line for scripted or headless operation. If `--input` is provided, the GUI is skipped entirely.

```bash
# Convert a directory to JPEG at quality 85
python imgconverter.py --input ./photos --format jpeg --quality 85

# Convert to WebP with 4 workers, output to specific folder
python imgconverter.py -i ./photos -o ./output -f webp -w 4

# Convert selected files directly
python imgconverter.py --files ./IMG_001.heic ./render.png -o ./output -f webp

# Dry run — list files that would be converted
python imgconverter.py --input ./photos --dry-run

# In-place conversion (saves next to originals, originals go to the Recycle Bin)
python imgconverter.py --input ./photos --in-place

# Strip metadata and resize
python imgconverter.py --input ./photos --strip-metadata --resize max_dim:1920

# Convert to AVIF with sRGB color conversion
python imgconverter.py --input ./photos --format avif --srgb

# Convert to JPEG XL (requires pillow-jxl-plugin)
python imgconverter.py --input ./photos --format jxl --quality 90

# Resize by scale percentage
python imgconverter.py --input ./photos --resize scale:50

# TIFF with LZW compression
python imgconverter.py --input ./photos --format tiff --tiff-compression lzw

# Editing: apply a "vintage" look with extra contrast and a white border
python imgconverter.py -i ./photos -f jpeg --adjust-preset vintage --contrast 10 --border 24

# Editing: grayscale + vignette + film grain
python imgconverter.py -i ./photos -f webp --grayscale --vignette 40 --grain 20

# Editing: resize + tint + export at Instagram post size
python imgconverter.py -i ./photos -f jpeg --tint "#3a6ea5@25" --social instagram-post

# Progressive JPEG with filename prefix, skip already-converted
python imgconverter.py -i ./photos -f jpeg --progressive --prefix "web_" --skip-existing

# Print version
python imgconverter.py --version

# Export redacted diagnostics for support
python imgconverter.py --support-bundle ./imgconverter_support.zip

# Print redacted local batch history
python imgconverter.py --history
```

**CLI flags:**

| Flag | Description |
|---|---|
| `-i`, `--input` | Source file or directory (enables CLI mode) |
| `--files PATH...` | One or more selected files/directories, used by shell integration |
| `-o`, `--output` | Output directory (default: `<input>/converted`) |
| `-f`, `--format` | Output format: `auto`, `jpeg`, `png`, `webp`, `avif`, `tiff`, `jxl`, `htj2k`, or a trusted plugin encoder format |
| `-q`, `--quality` | JPEG/WebP quality 50 to 100 (default: 92). For HTJ2K, 100 is lossless |
| `-w`, `--workers` | Parallel worker count (default: min(cpu_count, 8)) |
| `--in-place` | Convert next to originals and move each original to the Recycle Bin. Can't be combined with `--output` or `--proof` |
| `--recursive` | Scan subdirectories (default) |
| `--no-recursive` | Only scan top-level directory |
| `--dry-run` | List files and exit without converting |
| `--proof N` | Convert N representative files to a temp folder, report size deltas, then exit. Your originals aren't touched |
| `--strip-metadata` | Remove all metadata from output. Colors are converted to sRGB first, since the color profile goes too |
| `--strip-gps` | Strip GPS data and place names while preserving copyright and color profiles |
| `--strip-device` | Strip camera make, model, lens, serial numbers and owner (combine with `--strip-gps` for full privacy) |
| `--resize` | Resize images, e.g. `max_dim:1920` or `scale:50` |
| `--skip-existing` | Skip files where output already exists |
| `--progressive` | Save JPEGs as progressive |
| `--chroma-420` | Use 4:2:0 chroma subsampling for JPEG |
| `--render-dpi` | Draw SVG and PDF sources at this DPI. By default an SVG comes out at its own size and PDF pages at 150 DPI. The window always uses the defaults |
| `--jpegli` | Write JPEGs with Jpegli, which makes files about 4 to 15% smaller at the same look (needs `imagecodecs`) |
| `--lossless` | Save WebP in lossless mode |
| `--srgb` | Convert embedded ICC profiles to sRGB |
| `--prefix` | Prepend text to output filenames |
| `--suffix` | Append text to output filenames |
| `--template STR` | Output filename template with tokens (overrides prefix/suffix). Tokens: `{stem}` `{ext}` `{fmt}` `{src_dir}` `{rel_dir}` `{width}` `{height}` `{date[:FMT]}` `{seq[:###]}`. Example: `--template '{rel_dir}/{stem}_{width}x{height}'` |
| `--report PATH` | Write a versioned, redacted per-file JSON report after conversion, including metadata/provenance and performance evidence |
| `--support-bundle PATH` | Write a redacted diagnostic zip, then exit |
| `--history` | Print redacted local batch-session history as JSON, then exit |
| `--preset NAME` | Load a built-in or `~/.imgconverter/presets/NAME.json` preset. Flags you type win over the preset's values |
| `--list-presets` | List built-in and user presets, then exit |
| `--export-preset NAME PATH` | Export a preset as a shareable JSON bundle with metadata and CLI equivalent |
| `--import-preset PATH` | Import a preset bundle JSON file into `~/.imgconverter/presets/` |
| `--exclude PATTERN` | Glob pattern to exclude from scan (repeatable) |
| `--no-keep-dates` | Give converted files today's date. By default they get the original's modified date, and on Windows its created date too |
| `--capture-dates` | Give converted files the date the photo was taken (EXIF DateTimeOriginal, adjusted by OffsetTimeOriginal), and on Windows the same created date. Pictures without it get the original's dates |
| `--no-exiftool` | Skip the ExifTool tag-copy pass (use Pillow's EXIF/ICC/XMP only) |
| `--install-deps` | Install/upgrade all required + optional Python deps, then exit |
| `--list-plugins` | List plugin files and trust status without loading them |
| `--trust-plugin PATH` | Trust a plugin in `~/.imgconverter/plugins/` by recording its SHA-256 |
| `--untrust-plugin NAME` | Remove a plugin from the local trust manifest |
| `--tiff-compression` | TIFF compression: `none`, `lzw`, `deflate` (default: none) |
| `--png-level` | PNG compression level 1–9 (default: 6) |
| `--no-structure` | Flatten output (no subdirectory mirroring) |
| `--avif-speed N` | AVIF encoding speed 0-10 (default: 6). Lower = smaller, slower |
| `--avif-codec CODEC` | AVIF encoder: `auto`, `aom`, `rav1e`, `svt` (default: auto). Pillow's own wheels carry only aom; rav1e and svt need a Pillow built with them |
| `--png-lossy` | Run pngquant on PNG output for lossy size reduction |
| `--max-file-size SIZE` | Skip files larger than SIZE (e.g. `500MB`, `2GB`) |
| `--max-pixels N` | Reject decoded images above N pixels (default: 64,000,000) |
| `--max-decoded-bytes SIZE` | Reject decoded pixel estimates above SIZE (default: `512MB`) |
| `--max-frames N` | Reject animated or multi-page inputs above N frames (default: 256) |
| `--max-decode-seconds SEC` | Reject a source when decoding exceeds SEC seconds; `0` disables the limit |
| `--watermark SPEC` | Text or PNG watermark. Spec: `TEXT\|position\|opacity` |
| `--canvas WxH` | Pad output to canvas size with `--canvas-bg` fill |
| `--canvas-bg COLOR` | Canvas fill: `transparent`, hex color, or named color |
| `--canvas-fit pad\|crop` | `pad` (default) fits the whole picture on the canvas; `crop` fills the canvas and cuts off the edges that stick out |
| `--background COLOR` | Color behind transparent areas in JPEG files, as `#RRGGBB` or a name (default: `white`) |
| `--brightness N` | Brightness adjustment `-100..100` (0 = none) |
| `--contrast N` | Contrast adjustment `-100..100` (0 = none) |
| `--saturation N` | Saturation adjustment `-100..100` (0 = none) |
| `--sharpness N` | Sharpen `0..100` via unsharp mask (0 = none) |
| `--blur PX` | Gaussian blur radius `0..20` px (0 = none) |
| `--hue DEG` | Hue rotation `0..360` degrees |
| `--grayscale` | Convert output to grayscale |
| `--sepia` | Apply a sepia tone |
| `--invert` | Invert colors (negative) |
| `--vignette N` | Radial edge darkening `0..100` (0 = none) |
| `--grain N` | Film-grain noise overlay `0..100` (0 = none) |
| `--tint COLOR@N` | Color tint, e.g. `#3a6ea5@20` or `teal@30` (strength `0..100`) |
| `--border PX` | Solid border width in px (0 = none) |
| `--border-color COLOR` | Border color: `#RRGGBB` or named (default `#ffffff`) |
| `--adjust-preset NAME` | Named look before explicit flags: `vivid`, `muted`, `bw`, `vintage`, `cold`, `warm`. Numeric flags stack on top; toggles OR together |
| `--social PRESET` | Pad to a social-media canvas: `instagram-post`, `instagram-story`, `facebook-cover`, `facebook-header`, `x-header`, `youtube-thumbnail`, `linkedin-banner`, `og-image`. Overridden by an explicit `--canvas` |
| `--dpi N` | Set output DPI tag for JPEG/PNG/TIFF |
| `--icc PROFILE` | Embed ICC profile (`sRGB` or path to `.icc` file) |
| `--tone-map CURVE` | Turn HDR (PQ or HLG) pictures into normal ones: `none`, `reinhard`, `hable`, `clip`. Other pictures aren't touched |
| `--xmp-sidecar` | Emit `.xmp` sidecar alongside output |
| `--recompress` | Lossless JPEG→JPEG via jpegoptim/jpegtran |
| `--target-kb N` | Binary-search quality so the finished file, metadata included, fits N KB (1 KB = 1,000 bytes). The log line shows the quality, the file's size in bytes, the number of tries and, for a low-scoring JPEG, whether 4:2:0 color was used. When quality 50 is still too big and no `--canvas` is set, the picture is scaled down until it fits, and the log says so |
| `--target-kb-min N` | With `--target-kb`: the smallest size allowed, for forms that ask for a range such as 10–20 KB. The log says so when even quality 100 stays under it |
| `--target-psnr DB` | Binary-search quality to hit a minimum PSNR score |
| `--target-ssimulacra2 SCORE` | Binary-search quality to hit a minimum SSIMULACRA2 perceptual score (requires `ssimulacra2`). Stops at the first try that scores up to 5 points above the target |
| `--only-if-smaller PCT` | Discard output if not PCT% smaller than input |
| `--frames MODE` | Multi-frame: `first`, `all`, `animate` (default: first) |
| `--register-shell` | Install OS shell integration for selected files/folders. Add `--preset NAME` to convert with that preset |
| `--unregister-shell` | Remove shell integration |
| `--show-errors` | Show errors in a message box too. The file manager menu uses it, because nobody sees printed errors there |
| `--use-cache` | Skip files that were already converted with the same settings, as long as the output still exists with the same size |
| `--clear-cache` | Delete the conversion hash cache and exit |
| `--resume` | Continue the newest stopped batch with the same input, output and settings. Finished files are checked and skipped. Falls back to the older queue file when there's no matching batch |
| `--watch` | Watch the input directory and convert files as they arrive or change. What was converted is remembered between runs, and an in-place folder never converts its own output again. Uses watchdog events when installed, otherwise polling |
| `--watch-interval SEC` | Polling/debounce interval for `--watch` mode |
| `--cpu-priority {normal,low}` | Process priority: `low` keeps the system responsive during large batches |
| `--use-processes` | Use process workers instead of threads for conversion |
| `--sidecar-history` | Write per-output `.imgconverter.json` reproducibility sidecars |
| `--backend BACKEND` | Select `pillow` or experimental `vips` backend |
| `--backend-info` | Print backend capability JSON, then exit |
| `--backend-benchmark PATH` | With `--backend-info`, benchmark each available backend against one image |
| `--format-matrix` | Print input/output format capability matrix as JSON (support, metadata caveats, install hints), then exit |
| `--verify-quality` | Run optional external quality metrics after conversion |
| `--drop-gain-maps` | Save plain SDR pictures: HDR photos lose their gain map and `hdrgm` XMP and keep the same base picture, for sites and prints that show HDR washed out |
| `--progress` | Emit JSON Lines per-file events to stderr for machine consumption |
| `--when-done ACTION` | Action after a clean batch: `nothing` (default), `close`, `sleep`, `shutdown`; skipped when any file fails so exit codes stay truthful |
| `--stdin-files` | Read file paths from stdin (one per line), mutually exclusive with `--input`/`--files` |
| `--stdin-null` | With `--stdin-files`, use NUL delimiter (for `find -print0`) |
| `--max-memory PCT` | Warn when free system memory drops below PCT% during conversion |
| `--dedup-warn` | Log near-duplicate image pairs using perceptual hashing (requires `imagehash`) |
| `--dedup-skip` | Skip near-duplicates, keeping only the largest in each group (requires `imagehash`) |
| `--version` | Print version and exit |
| `--locale LOCALE` | GUI language override: `system`, `en`, or `es`; restart after changing the saved choice |

Parser, GUI, and README parity is guarded by `build_cli_parity_matrix()` and the test suite: every long CLI flag must be classified as GUI-backed, CLI-only, admin-only, or internal-only, and every user-facing flag must remain documented here.

Decode resource limits apply before and during source materialization across Pillow, HEIF, RAW, animated, and trusted-plugin decoders. The defaults are 64 million pixels, 512 MiB of estimated decoded pixels, and 256 frames. A limit failure is reported per file with stable error code `1001`; `--max-decode-seconds 0` leaves the time budget disabled.

Camera RAW and single-frame JPEG XL files are decoded in a helper process. It gets three times the decoded-bytes limit as memory (at least 2 GiB) and three minutes per file, or the `--max-decode-seconds` value when one is set. A file that crashes or hangs its decoder fails alone with a message saying so. Set `IMGCONVERTER_DECODE_IN_PROCESS=1` to decode in the main process instead.

Trusted plugins may register decoder, encoder, and storage shapes from `PLUGINS.md`. File plugins are pinned by file SHA-256, and package entry-point plugins are pinned by a digest of their installed module and distribution metadata files. Registered decoders are included in scans, registered encoders can be selected with `--format <fmt>` or from the GUI format menu, and registered storage schemes appear in the startup support summary.

Plugin hooks use API version `1` and capability schema `1`. A hook-bearing
plugin must declare `PLUGIN_API_VERSION = 1` and a literal
`PLUGIN_CAPABILITIES` map with `decoders`, `encoders`, `storage`, and boolean
`network` keys; those lists must exactly match the hooks returned by
`register(opts)`. Remote storage schemes such as `s3`, `https`, and `webdav`
must declare `network: True`. Incompatible, incomplete, or mismatched
registrations are rejected before any hook reaches conversion. The trust
manifest migrates older schema-1 records without discarding hashes, and the
review/support inventories show the declared API, storage, and network policy.
Trusted plugin code still runs in ImgConverter's process and is not sandboxed;
hash trust is consent and change detection, not containment.

`--backend pillow` is the default fidelity path. `--backend vips` is an experimental quality-only fast path for huge images; it requires explicit `--format` and `--strip-metadata`, and rejects Pillow-only transforms such as resize, watermark, canvas, tone-map, ICC override, quality targets, and XMP sidecars. Run `python imgconverter.py --backend-info` for the current capability matrix, or add `--backend-benchmark ./image.jpg` for an opt-in single-image timing report.

**Reports and evidence:**

`--report` writes a JSON document with `schema_version: 1` and a nested
`performance` record. Per-file `evidence` records carry the output format and
backend, input/output dimensions when available, byte counts, elapsed seconds,
warnings, and an explicit memory sample object. The sample is disabled unless a
report is requested and uses Python `tracemalloc` allocations only; native
codec memory is reported as unmeasured. Source and output paths are redacted to
names/placeholders so reports can be shared safely. Support bundles expose the
same evidence schema and native-codec inventory without uploading telemetry.

**Crash logs:** when something unexpected goes wrong, the app writes a log to
`~/.cache/imgconverter/crashes` and shows where it is. Folder names are taken
out, the last ten logs are kept, and a support bundle includes them. Nothing is
sent anywhere.

**Preset JSON:**

User presets live in `~/.imgconverter/presets/*.json`. Presets should include `schema_version: 2`; legacy GUI keys such as `fmt`, `progressive_jpeg`, and `png_compress_level` still load, while CLI-shaped keys such as `format`, `template`, `exclude`, `max_file_size`, `target_kb`, and `sidecar_history` now apply through the same normalized preset path in GUI and CLI.

```json
{
  "name": "AVIF Proof",
  "schema_version": 2,
  "format": "avif",
  "quality": 77,
  "template": "{rel_dir}/{stem}_{seq:###}",
  "avif_speed": 3,
  "avif_codec": "aom",
  "watermark": "Demo|bottom-right|0.6",
  "canvas": "1920x1080",
  "canvas_bg": "#101010",
  "background": "white",
  "exclude": ["cache/**", "*.tmp"],
  "max_file_size": "500MB",
  "target_kb": 200,
  "xmp_sidecar": true,
  "sidecar_history": true,
  "strip_metadata": true
}
```

**Exit codes:**

| Code | Meaning |
|---|---|
| 0 | All files converted |
| 1 | Partial failure (some converted, some failed) |
| 2 | Input error (bad path, malformed flag value) |
| 3 | Required dependency missing (e.g. `--format jxl` without `pillow-jxl-plugin`) |
| 4 | Disk full / not enough space for estimated output |
| 5 | User cancelled (Ctrl-C / Cancel button) |
| 6 | Every file in the batch failed |

## How It Works

```
Source Directory          ImgConverter                 Output
 photos/                                                converted/
  ├─ IMG_001.heic   ──→  pillow-heif decoder    ──→    ├─ IMG_001.jpg
  ├─ IMG_002.avif   ──→  Pillow processing      ──→    ├─ IMG_002.jpg
  ├─ shot.webp      ──→  EXIF/ICC passthrough   ──→    ├─ shot.jpg
  ├─ photo.cr2      ──→  rawpy demosaic         ──→    ├─ photo.jpg
  └─ render.qoi     ──→  Pillow QOI decoder     ──→    └─ render.jpg
```

## Tech Stack

- **[pillow-heif](https://github.com/bigcat88/pillow_heif)** — HEIC/HEIF/AVIF decoding
- **[pillow-jxl-plugin](https://github.com/niclas-niclas/pillow-jxl-plugin)** — JPEG XL decoding (optional)
- **[rawpy](https://github.com/letmaik/rawpy)** — Camera RAW demosaicing via libraw (optional)
- **[Pillow](https://python-pillow.org/)** — image processing, WebP/TIFF/BMP/JP2/ICO/QOI decoding, output encoding
- **[PyQt6](https://www.riverbankcomputing.com/software/pyqt/)** — GUI framework

## Known Limitations

- **HDR layers** (gain maps) stay in Ultra HDR JPEGs converted to JPEG, resized, turned or color-edited, when pyvips 3.2 with libvips 8.18 is installed. iPhone HDR photos (HEIC) converted to JPEG become Ultra HDR JPEGs the same way. They're written both the ISO 21496-1 way and with the older `hdrgm` XMP that Android 14 and older browsers read. Other formats, padding, borders and installs without pyvips leave the layer out, and the log says so. The photo looks normal, but an HDR screen won't brighten its highlights. A HEIC that loses its layer that way keeps a copy of the original as `.gainmap.heic` when it's converted into another folder. Lossless recompress keeps the layer.
- **Depth.** Photos are written with 8 bits per color in every format, so 10-bit HEIC and 16-bit color sources are reduced and the log says so. 16-bit gray stays 16-bit in PNG, TIFF and JPEG XL.
- **Apple Live Photo** motion data and depth maps cannot be preserved in any static format.
- **Camera RAW metadata** — rawpy performs a full demosaic; EXIF is not carried through. Use ExifTool as a post-pass if needed.
- **QOI** has no metadata support by design — nothing to preserve.
- **HEIC odd dimensions** may produce artifacts in some downstream decoders (libheif/codec limitation).

## License

ImgConverter's own code is MIT licensed (see [LICENSE](LICENSE)).

The Windows exe also contains PyQt6, pillow-jxl-plugin and the x265 encoder, which are under the GNU GPL. That makes the exe as a whole GPL v3 software. [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt) lists every bundled component with its license and where to get its source. It ships beside the exe in each release, and the Tools page opens it from "Third-party licenses".
