# Changelog

All notable changes to ImgConverter will be documented in this file.

## [Unreleased]

### Added

- **GIMP files convert too.** An XCF comes out as its flattened image, layers blended the way GIMP shows them. It needs `gimpformats`, which the packaged app includes.
- **OpenEXR and DPX/Cineon files convert too.** EXR renders and log-encoded film scans hold light brighter than white, so they're tone-mapped to normal 8-bit sRGB with highlights rolled off instead of clipped. Log DPX and Cineon files are turned back into linear light first, and other DPX files keep their values. They need `OpenImageIO`, which the packaged app includes.
- **Photoshop and FITS files convert too.** A PSD comes out as the flattened image Photoshop saved with it (layers aren't exported one by one). FITS images from telescopes and astronomy cameras keep their real 16-bit values, which Pillow alone reads wrong when the file stores them the usual unsigned way, and deeper data is stretched from the darkest to the brightest value.
- **Python 3.15.** The suite passes on 3.15.3. `.[jxl]` and `.[all]` leave pillow-jxl-plugin out there, because it has no 3.15 wheel yet and building it needs Rust. The release gate keeps building the exe on 3.14: PyInstaller 6.22.3 leaves `python3t.dll` out of a 3.15 exe, so the gate refuses until a release fixes that.
- **Drop HDR gain maps** (`--drop-gain-maps`, preset key `drop_gain_maps`): plain SDR output for sites and prints that show HDR photos washed out. JPEG output carries no gain map and no `hdrgm` XMP, and the base picture stays the same.
- Regression tests from other converters' bugs: a Lightroom-style single-page TIFF, a tiled iPhone HEIC and a semi-transparent PNG go to every output, with alpha checked, and an opt-in soak test (`IMGCONVERTER_SOAK=1`, on in the release gate) checks that a 300-file RAW batch keeps its memory.
- **Size targets for upload forms**: a minimum size (`--target-kb-min`, preset key `target_kb_min`) next to the target, and **Crop** beside the canvas size (`--canvas-fit crop`, preset key `canvas_fit`) so a form's exact pixels are filled instead of padded. When quality 50 is still over the target and no canvas is set, the picture is scaled down until it fits, and the log says so.
- **Use the date the photo was taken** (`--capture-dates`): converted files get EXIF DateTimeOriginal, adjusted by OffsetTimeOriginal, as their modified date and on Windows their created date. Pictures without it get the original's dates.
- **Linux builds.** `packaging/linux/build_in_vm.py` makes a one-file Linux binary, a `.deb` and a Flatpak in a throwaway Debian 12 guest under QEMU, with no Docker, containers or WSL. The guest converts a test picture with each one and screenshots the window. The `.deb` adds a menu entry and "Open with" for every type the app reads, and its glibc and libstdc++ floors are measured from the bundled libraries rather than guessed. The binary and the `.deb` run on glibc 2.34 and newer, so on Ubuntu 22.04 and RHEL 9 too: libstdc++, libgcc_s, libexpat and libmvec come from the system instead of the build guest. `--try-on ubuntu-22.04` then installs the binary and the `.deb` in a fresh Ubuntu 22.04 guest and tries them there. The Flatpak's metainfo has a screenshot and the current release. `--flathub` builds the Flatpak from source the way Flathub does, on KDE's runtime with Riverbank's PyQt base app, then converts a JPEG and a HEIC with it and runs Flathub's linter on it. It builds LibRaw and rawpy for camera RAW files and adds gimpformats for GIMP files. JPEG XL and SVG support are built from their Rust sources too.
- **SVG and PDF files convert too.** An SVG comes out at its own size with its transparency kept, and every page of a PDF becomes its own picture named `<name>-p1`, `<name>-p2` and so on (150 DPI unless you say otherwise). `--render-dpi` draws both at any resolution up to 2400. They need `resvg-py` and `pypdfium2`, which the packaged app includes. Without them a scan now says how many files it left out and what to install, and it does the same for Camera RAW and JPEG XL.
- **HTJ2K output.** Pick HTJ2K (or `--format htj2k`) to write High-Throughput JPEG 2000, which DICOM and cinema pipelines accept and which encodes far faster than classic JPEG 2000. Files come out as a bare `.j2c` codestream. Quality 100 is lossless and anything lower is lossy. A codestream can't carry EXIF, XMP or a color profile, so colors are converted to sRGB and you get a note about the rest. It needs `imagecodecs`, which the packaged app includes. ImgConverter also reads `.j2c` and `.jpc` files now, HTJ2K ones included.
- **A Windows installer.** `ImgConverter-Setup-<version>.exe` installs for your account without asking for an administrator, adds a Start menu entry and puts ImgConverter under "Open with" for every format it reads. It can add the right-click menu too, and the uninstaller removes all of it. The one-file exe is still there for people who'd rather not install.
- **Open pictures straight into the window.** `ImgConverter.exe photo.jpg`, "Open with" and dropping files on the app icon now start the window with those files as the batch (a folder becomes the source).
- **Apple ProRAW photos look the way the iPhone showed them.** LibRaw ignores the tone curve and the local gain table a ProRAW DNG carries, so these photos came out flat, grey and dark in the shadows. ImgConverter now applies the file's baseline exposure, gain table and tone curve itself. On the iPhone 12 Pro sample from raw.pixls.us, the result scores 55.5 in SSIMULACRA2 against the preview Apple rendered into the file, up from -31, and the average color difference (ΔE76) falls from 9.3 to 3.9. It adds about two seconds per 12-megapixel photo. Other RAW files develop as before.
- **Smaller JPEGs with Jpegli.** Turn on Jpegli encoder (or pass `--jpegli`) and JPEGs are written by Google's Jpegli instead of libjpeg-turbo. On a dozen test photos compared at the same SSIMULACRA2 score, files came out 11 to 15% smaller with 4:2:0 chroma and 4 to 6% smaller at 4:4:4 up to quality 85. Above that, 4:4:4 files are about the same size. Metadata, color profile and DPI are kept just as before. It needs `imagecodecs` (`pip install imagecodecs`), which the packaged app already includes. Without it, Pillow writes the file and says so.
- **Convert with ImgConverter sits in the first level of the Windows 11 right-click menu.** No more digging through Show more options. `--register-shell` installs a small signed package for it, and Windows asks once for permission to trust its certificate. The key that signed it is thrown away at build time, so that certificate can't vouch for anything else. `--unregister-shell` removes the package and the certificate. The classic entry under Show more options stays.
- **iPhone HDR photos stay HDR as JPEG.** An iPhone HEIC with Apple's HDR gain map now becomes an Ultra HDR JPEG, so HDR screens and browsers still brighten its highlights while everything else shows the normal photo. Apple's gain map is translated to the Ultra HDR kind using the headroom the iPhone stored with the photo (the math follows Apple's documentation and John C F's apple-hdr-heic). It needs pyvips, like the Ultra HDR bullet below. Before, the HDR part was dropped and the original was kept beside the JPEG as `.gainmap.heic`.
- **Ultra HDR JPEGs stay HDR.** Converting one to JPEG keeps its gain map through resizing, turning and color edits, so HDR screens still brighten its highlights. The gain map is described both the ISO 21496-1 way and with the older `hdrgm` XMP, so Android 14, older Chrome and older editors see it too. This needs pyvips. Without it, the log says the layer was dropped and how to keep it. Outputs that lose the layer no longer carry XMP that still points at it.
- **Compare before and after.** Double-click a file in the scan table, or right-click it, to see the original and the output side by side with a draggable divider. Zoom and pan move both sides together, both file sizes are shown, and the quality slider re-encodes the preview as you move it.
- **Quality targets and reports in the window.** Advanced options now has Target PSNR and Target SSIMULACRA2 next to Target KB, plus a quality check after saving. They load from presets and stay set between launches. The report button exports JSON as well as CSV.
- GIF files are accepted as input. An animated GIF becomes an animated WebP or PNG with the same frames and timing when Multi-frame is set to animate, and its first frame otherwise. The frame and pixel limits apply to it like to any other animation.
- **Undo for in-place batches.** When a batch finishes, one click puts every original back from the Recycle Bin and moves the new files there instead. A file it can't put back is named in the activity log.
- **Pick the color behind transparent images.** JPEG can't store transparency, so see-through areas used to turn black or show hidden colors. They're white now, and you can choose another color in the Output recipe or with `--background`. The libvips backend follows it too.
- **JPEG to JPEG XL without any loss.** A JPEG that isn't resized or edited is repacked, which usually saves around 20%, and the original JPEG can be restored from it bit for bit. The log says when that wasn't possible.
- A batch started in the window can be resumed. If the app crashes or a batch is stopped, a bar offers to convert the files that are left, with the settings the batch started with, and files already done aren't converted twice.
- The update check can be turned on. A switch on the Tools page, off by default, asks GitHub for the newest release once a day and sends nothing else. When a newer version exists, a bar says so and links to the download page.
- Converted files keep the original's file dates, so albums still sort by when the photos were taken. The modified date is copied everywhere and the created date on Windows too. It's on by default. Turn it off with "Keep the original's file dates" in the advanced options, or `--no-keep-dates`.

### Changed

- A SSIMULACRA2 target stops searching at the first try that scores up to 5 points above the target. On a 100-image test set at a target of 70 that took 3.0 encodes per image instead of 5.4, for files about 6% larger, and every image still met the target. The log line shows the number of tries.
- With a size or SSIMULACRA2 target, a JPEG that scores below 60 is tried again with 4:2:0 color. The smaller file wins for a score target and the better-looking one for a size target, and the log says which was used. The Advanced header now names what the panel holds; it used to promise "Auto chroma".
- In-place originals go to the Recycle Bin (Trash on macOS and Linux). When a file can't be moved there, it stays where it is and the summary lists it.
- **JPEG 2000 files and C2PA checks run in the helper process,** like camera RAW, JPEG XL, PDF and SVG already did. OpenJPEG and the C2PA SDK are native code, so a damaged file that crashes or hangs them now fails alone, inside the helper's memory and time limits, instead of taking the app with it. A C2PA check that fails that way reports the file as not verified.
- **Higher minimum versions, and the release gate tests them.** The floors are now PyQt6 6.11, pillow-jxl-plugin 1.3.8 and c2pa-python 0.39.2. At the old ones, 16-bit gray couldn't be saved as JPEG XL, Qt 6.10's bundled C++ runtime made OpenImageIO crash when it wrote an EXR, and C2PA manifests were read with c2pa-rs 0.88.0, from before its security fixes. `packaging/release_gate.py` now runs the suite a second time with every package at its declared minimum and opens the window there.
- **The README says how to run the tests**: `python -m pip install -e .[all,dev]` and then `python -m pytest`, which runs every test, the window tests included. On a fresh clone that is 899 passed and 71 skipped, the skips being tools that aren't installed.
- The Windows exe leaves out Qt's software OpenGL renderer (`opengl32sw.dll`), which PyInstaller adds to every Qt app. ImgConverter draws with plain widgets and never uses OpenGL. The exe is 7.7 MB smaller and unpacks 20.6 MB less at each start. The release gate fails if the file comes back.
- State files, the update check and duplicate detection live in the `imgconverter_lib` package, which needs neither Qt nor the main script. Each function takes the paths it works on, so the app looks them up when it calls. Run the app from the folder that holds both, or install it with pip.
- The package no longer claims Python 3.15: the JPEG XL plugin has no build for it yet, so the full install fails there. Python 3.11 to 3.14 are claimed and tested. The release gate takes `--test-python` to run the suite on more interpreters and fails unless both the oldest and newest claimed versions passed.
- `--use-processes` needs about 740 MB less memory per worker.
- Batches with ExifTool run about five times faster, because one ExifTool process handles many files. No console windows flash up for helper programs.
- A run that finds no photos to convert exits with code 2 and says so. It used to exit with 0, which looked like success.
- `--watch` remembers what it converted. After a restart it only handles new and edited files, and no longer makes numbered duplicates of everything in the folder.
- Needs Python 3.11 or newer, Pillow 13 and pillow-heif 1.9.0. Older Pillow and libheif versions have known security holes, two of them critical.
- `--tone-map` only touches real HDR pictures (PQ or HLG) and uses their actual brightness curve. Normal wide-color photos used to be darkened by it. An HDR photo converted without it gets a note that it will look pale.
- When an output has fewer bits per color than the original, the log says so.

### Fixed

- Reports name the program that made a picture's Content Credentials when the manifest follows C2PA 2.x, which lists it under `claim_generator_info` instead of `claim_generator`. The report's claim generator was empty for those, and c2pa-python writes them now.
- **The window opens on PyQt 6.11.** There the system's contrast-preference change is a plain method rather than a signal, and connecting to it stopped the app before its window appeared. The theme now follows contrast changes only where Qt signals them.
- A stuck ExifTool started through a wrapper script (a `.cmd` file or a shell script) now ends when its time is up, along with everything it started. Before, the conversion waited on it for good, and so did Stop.
- **The whole app is in Spanish now.** Every screen, dialog, tooltip and message has a Spanish translation, and the labels were trimmed so nothing scrolls sideways at the smallest window size. Before, about 9% was translated and most pages came out half in English. Any future language shows up in the picker only once at least 95% of its text is translated.
- An HDR PNG (PQ or HLG) converted to PNG without tone mapping keeps its `cICP`, `mDCV` and `cLLI` chunks, so HDR screens still show it as HDR. Tone mapping or a chosen color profile drops them. AVIF output still can't carry them (Pillow's encoder has no setting for it), so the warning stays there.
- **Size targets count a KB as 1,000 bytes and measure the finished file.** Target KB and `--target-kb` counted 1,024-byte KB and checked the size before ExifTool copied the camera's tags, so an 840 KB target on a Nikon NEF reported success and wrote 868,151 bytes. The file is now measured as written, tags and any HDR gain map included, and when they push it over, the quality search runs again in the room they leave. A target that still can't be reached is reported with the file's size in bytes, and animations and page sequences say when a file goes over.
- **Big folders no longer freeze the window.** With 10,000 files, loading previews locked the app for about half a minute. The scan table now fills in small steps, makes previews only for the rows you can see, and sorts the Size and Est. Output columns by size instead of alphabetically.
- The Batch summary tiles no longer print each number over its label, and the sidebar shows the whole app name. Both happened on Linux (DejaVu Sans), and the tiles also overlapped on Windows in a 1280×800 window. The summary row was held to 240 px and the sidebar to 214 px; both now grow to what their text needs in the font in use.
- **`pip install imgconverter[all]` works on Python 3.11 again.** imagecodecs, which Jpegli and HTJ2K need, now requires Python 3.12, so the whole install failed on 3.11. It's skipped there now, as it is by `--install-deps`, which used to report it as failed and blame the system's pip setup. Everything else installs, and Jpegli and HTJ2K say they need imagecodecs.
- Choosing rav1e or svt as the AVIF encoder no longer fails every file. Pillow's own wheels encode AVIF only with aom, so the GUI greys out encoders the installed Pillow lacks, `--avif-codec` stops before the batch with a clear message, and a preset or saved setting that names one loads as Auto with a note. The help no longer claims a speed and size order nobody measured: on 24 test photos at the same SSIMULACRA2 score, aom made files 13 to 21% smaller than rav1e and svt.
- Converting a repacked JPEG XL file back to JPEG gives back the original JPEG bit for bit, instead of encoding the picture again. Metadata you strip comes out without touching the pixels. When a resize, an edit, a watermark, a DPI or a size target changes the picture, it is encoded as before and the log says why.
- XMP stored in a JPEG XL source (titles, ratings, edits) is copied without ExifTool. It used to vanish unless ExifTool was installed. When the XMP is Brotli-compressed inside the file, the log says it wasn't copied.
- A name template that comes out empty, such as `{rel_dir}` for a file right in the source folder, uses the source's name. It used to write a hidden `.jpg` and then `.jpg_1`. A name too long for the file system is shortened before the extension instead of failing every file, and the log says so.
- The support bundle's logs no longer carry folder names. Only paths under the home, AppData and Temp folders were cleaned before, so a line about `D:\Photos\Jane Doe\x.jpg` went out as written. Every path now keeps just its file name, relative and drive-relative ones included. Cleaning a long line of quotes and slashes took seconds and now takes milliseconds.
- Size and quality targets (`--target-kb`, `--target-psnr`, `--target-ssimulacra2`) could save at quality 72 and report "not achieved" when another quality would have met the target. The search kept its first miss over every later hit. On a 100-image test set, a SSIMULACRA2 target of 70 was met for 50 images before and for all 100 now.
- In-place runs could lose photos. Workers that wanted the same output name overwrote each other, and both originals were then deleted. Every output now claims its own name.
- Multi-page TIFF, HEIC bursts, animations and stereo photos kept only their first picture in an in-place run while the source was deleted. The source now stays, and the result says "kept original: 1 of 3 frames written".
- Lossless recompress, animated output, page exports and the libvips backend no longer write over other files or their own source. Every path writes a temp file, decodes it completely, and only then gives it a real name.
- In-place lossless recompress keeps the original when no optimizer is installed. It used to re-encode it with quality loss.
- Lossless recompress steps aside when you also resize or edit the image. It used to ignore the edits.
- Page exports with a template that has no `{seq}` get a page number. They used to end up as one file.
- The libvips backend refused every format because of a wrong library call. It works again, turns photos the right way up and keeps their colors.
- An existing `.xmp`, Live Photo video or depth map next to an output isn't overwritten anymore.
- A crash or power failure during an in-place run can't leave a photo without its name or with an empty file anymore.
- In-place runs keep the source when an icon file holds several sizes, when an animation lost frames, or when a plugin's output can't be opened to check it. Phone photos with an HDR gain map count as one picture.
- The libvips backend refuses cut-off files (an uncompressed TIFF included) instead of filling the missing part with gray or black, handles large rotated photos, and closes WebP sources so they can be moved.
- Exported pages get normal file permissions. On Windows with Python 3.13 only the current user could open them.
- `--strip-metadata`, `--strip-gps` and `--strip-device` now remove what they name in every format. JPEG XL kept GPS and serial numbers, XMP kept its own copy of the location, and a Google Photos sidecar put it back. Live Photo videos and HDR originals aren't copied along when you strip.
- Colors stay right with `--strip-metadata`. The image is converted to sRGB before its color profile is dropped.
- Outputs made with ExifTool installed no longer carry a "Rotate 180" tag, and `--srgb` no longer gets the old color profile back.
- ExifTool also reads photos whose name has characters outside the system's language, or a percent sign.
- If ExifTool damages an output, its changes are undone. The finished file is checked after ExifTool ran.
- Google Photos sidecars never replace the camera's own capture time. A missing time is written with its UTC offset.
- `--recompress` strips metadata as asked, keeps the rotation, and works on read-only files and in folders with non-English names.
- `--proof` with `--in-place` sent the sampled originals away. The two can't be combined anymore, and a trial run never touches a source.
- An in-place watch folder converted its own output again on every start, so a 50% resize kept shrinking the same photo. Converted photos are recognized now, even after a rename, a copy or a crash. The first start after this update still handles every photo in the folder once.
- Watch folders pick up photos that were still being copied, were open in another program or were edited later. If the folder is deleted or its drive goes away, watching starts again when it's back. Everything that goes wrong is shown.
- Pressing Ctrl-C in watch mode finishes the photo in progress first.
- `--in-place` works on a folder. It found nothing before, because the folder counted as its own output.
- `--resume` no longer converts finished in-place photos a second time.
- Flags you type win over `--preset`, as the README says. Presets also bring along their edits, border and GPS or camera removal, which the command line used to ignore.
- `--use-cache` makes an output again when it's missing or has a different size.
- Dropped images convert again. Before, dropping or pasting an image filled in the list, but Convert stayed off.
- Paste takes files copied in Explorer too, and a pasted picture now lands in Pictures instead of a hidden cache folder. Pasted pictures left in that cache are cleared after a day.
- Dragging files into the window with Shift held can't make Explorer delete them any more.
- The suggested output folder follows the source folder until you pick one yourself. It used to stay on the first folder you ever opened.
- Files that were still converting when you pressed Cancel now finish and show up in the results and in History. In-place mode could move originals away in that moment and report zero conversions.
- Cancel and Pause also work between files that have several frames.
- "Find similar images" could crash the app the moment it finished. So could closing the window while a watch profile was running.
- A new scan or drop no longer freezes the window until the last large thumbnail is done.
- After an in-place batch, Convert stays off until you scan again. A second click used to compress the same photos again.
- A motion photo stays in place when only its picture could be converted. Its video used to be lost without a word, and lossless recompress dropped it too. Recompress now keeps the video, the HDR layer and every extra picture in the file.
- A cursor file with several sizes stays in place, like icons already did.
- An edit you save while an in-place batch is replacing that photo is never overwritten.
- Compressed TIFF output (LZW or Deflate) works for photos with camera or GPS details. It used to fail with "Error setting from dictionary", and now the details are kept. TIFF output also keeps the XMP block, which holds copyright, ratings and keywords, with or without ExifTool.
- Lossless recompress with GPS or device removal keeps the IPTC caption and copyright. It only takes out the place names or the program name.
- GPS removal also covers a few more places: GeoRSS points, DJI rangefinder targets, shot locations, and the place names Panasonic, Leica, Ricoh, Samsung and Nikon cameras write into their maker notes. Device removal covers camera firmware, camera labels, flash models and the names of editing programs.
- Removing metadata converts photos with a linear color profile to normal sRGB, even when the profile's name starts with "sRGB". They used to come out far too dark.
- Google Photos dates fill in only what's missing. An existing digitized date stays, a date of all zeros counts as missing, and photos from before 1970 work.
- A read-only original that couldn't go to the Recycle Bin stays read-only.
- An unexpected error no longer closes the app without a word. It says what happened, saves a log you can attach to a bug report, and keeps running. The log stays on your computer and has no folder names in it.
- The right-click menu in Explorer works with the packaged app. It passed a script path the app couldn't use, so nothing was converted. If a conversion from that menu fails, a message now says why.
- The packaged app opens camera RAW and JPEG XL files and can find similar images. Earlier downloads left those parts out.
- `--register-shell` uses the preset you give it with `--preset`.
- When a photo has an HDR layer and the output doesn't, the log says so.
- An in-place lossless recompress that can't make a photo smaller leaves it alone.
- An edit you save in another program while an in-place batch replaces that photo is kept. The batch used to wait until the other program let go, then replaced the edited photo.
- The log no longer marks a normal metadata copy as a warning for every photo.
- Colors match their profile in every output. CMYK, LAB and gray pictures could be saved with a profile that belongs to other colors, or lose their transparency. A damaged profile is left out, and the log says so.
- 16-bit gray scans and X-rays keep their tones in every format. They came out almost white, 12-bit ones almost black, and scans stored as "white is zero" as negatives. PNG, TIFF and JPEG XL now keep all 16 bits.
- 16-bit scans no longer look all white in the file list or count as duplicates of each other.
- JPEG XL works at quality 100. It always failed before, and now it's lossless.
- Padding a photo to a canvas keeps half-transparent edges as they were.
- JPEG XL files made from pictures without EXIF keep their caption and other XMP details when ExifTool is installed. ExifTool refused to write them, and every such file got a warning.
- File name templates can't hide or mix up results anymore. `{date:%H:%M}` wrote the photo into an invisible part of an empty file, and `Scan 2026.01.05` lost its last part. Characters Windows doesn't allow become a hyphen, also in the prefix and suffix, and the extension is always added at the end.
- `{fmt}` in a template gives the real format when you convert with Auto, and `{rel_dir}/{stem}` no longer warns about files right in the source folder.
- Files are opened only as the type their extension stands for. A renamed EPS, TGA or other picture the app doesn't support is refused, so Ghostscript never runs on one. When the file is really another supported type, the message names it and says what to rename it to: "content doesn't match .jpg: it's a WebP file. Rename it to .webp to convert it".
- Gray TIFFs with 32-bit or fractional values no longer come out nearly black when a few pixels are brighter than white or the picture is resized.
- Animated GIFs and APNGs with clear areas stay clear when converted to WebP. They used to get a black background.
- 16-bit PNGs that mark one color as clear keep their transparency.
- A picture with a broken color profile converts without it instead of failing, and an RGB photo tagged with a grayscale profile keeps its colors in JPEG XL.
- Animations made from pages with different color profiles show every page in the right colors.
- HDR photos in Display P3 JPEG XL and gray HDR pictures are tone mapped with the right brightness and colors, also when you choose an output profile. A monitor profile like "Dell P2084H" isn't mistaken for HDR anymore.
- Presets with a percent sign in their name work from the Explorer menu.
- Crash logs leave out folder names with apostrophes in them, and harmless Windows errors no longer create a crash log.
- Batches of thousands of files no longer slow down as they go. Progress is added to the end of a file per batch instead of rewriting one big file for every step, and a second batch no longer replaces the record of the first, so `--resume` can still pick up an older one.
- Two crashes at the same moment no longer overwrite each other's crash log.
- Camera RAW files come out brighter, with the right mid-tones. They were developed with the video (BT.709) curve and then treated as sRGB, which made every RAW conversion darker than it should be.
- Checkboxes that are off now have a visible outline. Before, an option that was off looked like plain text, the one that replaces originals included. Checked boxes are filled blue with a check mark, and disabled ones are dimmer but still visible.
- History, presets, watch profiles and the resume queue are no longer marked as damaged when another program holds the file for a moment. Only a file that really can't be parsed is set aside.
- An older version no longer overwrites watch profiles, plugin trust or the resume queue saved by a newer one. Watch profiles from a newer version are shown read-only with a note saying so.
- In-place output keeps the original's permissions. A read-only photo stays read-only on Windows, and a private one on Linux or macOS stays private instead of coming back readable by everyone. Undo still puts the original back.
- `--in-place` uses the Recycle Bin on machines without display libraries, such as a server. It used to keep every original and write `photo_1.jpg` beside it, because the whole window toolkit had to load. When PyQt6 isn't installed at all, the result says it's needed.
- The Convert page fits its window. At the default size part of the output recipe sat off to the right behind a sideways scroll bar. Source and Output recipe now sit side by side only when both fit, and stack otherwise. The Format box reads "Auto (JPEG or PNG)" instead of a cut-off sentence.
- Screen readers announce every search box, filter and table on the History, Watch, Plugins and Tools pages. Ten of them announced nothing. With Windows high contrast turned on, the app uses the system's colors instead of its dark theme, and it switches when the setting changes.
- Clearing batch history and removing a watch profile happen right away, with an Undo button, instead of asking first. The command search button no longer shows a Ctrl+K shortcut that never worked.
- The Windows app now comes with THIRD_PARTY_NOTICES.txt, which lists every bundled component with its license and where to get its source. It ships beside the exe and inside it, and the Tools page opens it from "Third-party licenses". Because PyQt6, pillow-jxl-plugin and x265 are GPL, the exe as a whole is GPL v3, and the README now says so.
- Google Photos exports from the last two years get their dates, places and descriptions applied again. Takeout now names the sidecar `photo.jpg.supplemental-metadata.json`, shortens that on long names and puts a duplicate's number at the end (`photo(2).jpg` with `photo.jpg.supplemental-metadata(2).json`). All of these are found. A sidecar named only `photo.json` is skipped with a note when its title names a different file, such as `photo.png`.
- PNG text survives PNG to PNG conversion: AI image prompts (`parameters`), ComfyUI workflows, comments and titles. Compressed chunks stay compressed, with or without ExifTool. Stripping metadata removes them, and converting to a format that can't store them says so in the log.
- `--target-kb` measures the file it really writes, so it picks the highest quality that fits. It used to measure without the final save's optimization and often settled for a lower quality than needed.
- Very detailed or grainy images save as JPEG at high quality again. At quality 90 and up they could fail with "broken data stream when writing image file", because the encoder's buffer was too small for them.
- Starting a batch with JPEG XL files no longer decodes each of them once just to count frames, which made the start slow on big files.
- A photo saved with the wrong extension converts again, for example a WebP that a browser saved as `.jpg`. It's opened with the decoder for what it really is, and the log says "photo.jpg is a WebP file". Content the app has no decoder for, such as a PDF or a video, is still refused.

### Security

- **c2pa's native library can't be swapped from the working directory.** c2pa-python looks for `c2pa_c.dll` / `libc2pa_c.so` in the folder the app was started from before its own, and loads it as soon as it's imported, so a file with that name in the folder ImgConverter was started from was loaded into it. ImgConverter now imports c2pa from an empty folder of its own, so only c2pa's own library loads.
- ExifTool older than 13.68 is no longer used. Versions 13.20 to 13.67 can run code hidden in a photo's tags while copying them (CVE-2026-151084). With an older ExifTool, metadata is copied without it and each file says that 13.68 or newer is needed.
- An imported preset can no longer save itself outside the preset folder or turn on in-place mode. Its name is cut down to safe characters, and a preset made for in-place mode is imported with it off and a note saying so.
- An oversized JPEG XL or WebP file is refused from the size in its header, before any memory is spent on it. Both decoders used to allocate the whole picture first, so a 121-megapixel JPEG XL took about 728 MB before the limit turned it away.
- Camera RAW and JPEG XL files are decoded in a separate helper process with a memory limit and a three-minute time limit. A damaged file that crashes or hangs the decoder now fails on its own with a clear message, and the rest of the batch carries on. RAW support needs rawpy 0.28.0 or newer.

## [v3.9.3] — 2026-08-12

### Changed

- Drained the actionable roadmap after confirming remaining work is already captured in `Roadmap_Blocked.md`.
- Synchronized release metadata and recorded the local baseline verification results.

## [v3.9.2] — 2026-08-09

### Changed

- Synchronized release metadata after draining the active roadmap.

## [v3.9.1] — 2026-08-08

### Changed

- Replaced the generic stacked-image mark with an original, professional image-to-arrow identity across the runtime window, navigation rail, taskbar, tray, PNG master, multi-resolution Windows icon, README screenshot, and packaged executable.
- Added a deterministic icon build tool and regression coverage for transparent padding, exact brand colors, runtime asset loading, and required Windows icon sizes.

## [v3.9.0] — 2026-08-08

### Added

- Added a persistent local-only navigation rail with first-class Convert, History, Watch folders, Plugins, and Tools workspaces.
- Added live management pages for redacted batch history, on-demand watch profiles, exact-hash plugin trust review, file-manager integration, preferences, and privacy-safe exports.
- Added command search to every page, an anchored conversion action dock, responsive wide/compact compositions, and a shared midnight visual system across workflow and management surfaces.
- Added five ImageGen design references under `design/mockups/` and a deterministic, input-free Qt page snapshot renderer for visual regression and parity review.

### Fixed

- Preserved watch-profile conversion counts through schema sanitization so Converted today and recent automation activity survive application restarts.

## [v3.8.0] — 2026-08-08

### Added

- Added a shared decode resource policy across Pillow, HEIF, RAW, animated, vips, plugin, thumbnail, and watermark decode paths, with CLI/GUI controls for pixel, decoded-byte, frame, and optional time budgets.
- Added stable per-file resource-limit error code `1001`, structured report coverage, persisted GUI settings, and regression tests for oversized pixels/bytes, frame counts, and decode time.
- Added `packaging/release_gate.py` for isolated dependency installation, full-suite verification, unsigned PyInstaller builds, packaged CLI smoke tests, and machine-readable hash, dependency, SBOM, and provenance evidence.
- Added a crash-recoverable CLI batch journal with atomic per-file states, source/output hashes, incomplete-state retries, in-place source-delete evidence, and privacy-preserving path references for `--resume`.
- Added deterministic malformed-input, metadata/profile, animated-frame, auxiliary-container, mutation-fuzz, and decode-budget conformance coverage with bounded subprocess execution.
- Added a Qt runtime localization pipeline with OS/explicit GUI locale selection, persisted restart-safe language preferences, Spanish `.ts`/`.qm` catalogs, accessibility coverage, and reproducible Linguist extraction/compile tooling.
- Added unified persisted-state schema contracts and migrations for settings, presets, history, watch profiles, plugin trust, queues, journals, and the conversion cache, including safe newer-schema handling and corrupt-state quarantine.
- Added versioned performance evidence to JSON reports, backend benchmarks, and support bundles with redacted paths, dimensions, byte/timing/warning fields, native-codec inventory, and an optional Python allocation sample.
- Added a versioned plugin API and capability contract with atomic registration validation, explicit network/storage declarations, schema-2 trust-manifest migration, and review/support inventory coverage.

## [v3.7.0] — 2026-08-03

### Fixed

- Prevented failed same-format in-place conversions from deleting the original source, and ensured editing and lossy-PNG requests bypass the same-format no-op guard.
- Normalized ExifTool orientation after EXIF-transposed pixels, enforced metadata stripping in the libvips path, rejected invalid c2patool validation reports, and repaired ffmpeg-quality-metrics verification.
- Prevented watch and CLI scans from re-ingesting their own output folders, re-queued unstable watchdog candidates, excluded profile output from Run Now scans, and keyed conversion cache entries from the complete argument set.
- Made shell file commands space-safe, made directory scans cancellable with close-time waiting, and converted invalid GUI output-folder creation into inline validation feedback.
- Made selective EXIF stripping fail closed, published lossless JPEG recompression only after success, preserved palette transparency during edits, and scaled high-bit-depth inputs before RGB edits.
- Fixed thumbnail scanline strides, moved QPixmap creation to the GUI thread, and keyed thumbnail results by source path so stale loader signals cannot corrupt a refreshed review table.
- Ignored drag-and-drop events while scans or conversions are active so live batch state cannot be overwritten mid-run.
- Moved Find similar perceptual-hash work off the GUI thread with progress, cancellation, and close-time cleanup.
- Made CLI Ctrl-C return the documented cancellation code while preserving queue/report/history/progress state, made redirected output UTF-8 safe, validated proof counts, and required matching resume recipes.
- Made watchdog mode process pre-existing files consistently with polling and handle atomic-renamed files through their destination path.
- Hardened shell integration permission and filesystem failures so CLI operations return input errors and the Qt dialog keeps actionable error details inline.
- Connected the shell integration preset selector to command previews and installed context-menu commands with validated, platform-safe preset arguments.
- Reworded watch-folder profiles as explicit on-demand workflows and removed the inert Enable/Pause control while preserving legacy profile files.
- Hardened batch history rendering against foreign nested JSON shapes and non-numeric count/byte values so corrupt records remain reviewable instead of aborting the dialog.
- Made Run Now cancellation explicit, recorded cancelled profile runs, and removed the close-time GUI wait while retaining safe worker ownership until completion.
- Added the full 16-flag editing layer to the GUI Advanced options, including stacked look presets, social canvases, persistent controls, and updated CLI/GUI parity coverage.
- Corrected hue rotation to use all 256 Pillow HSV hue slots.
- Preserved variable animation frame durations and reduced multi-frame edit warnings to one per source file.
- Reduced watermark text measurement memory from the full image size to a 1×1 probe.
- Made trusted local plugin execution compile the exact bytes used for the trust hash, closing the reload window.
- Marked PEP 660 editable entry-point installs as requiring re-audit instead of granting metadata-only trust.
- Guaranteed C2PA SDK reader cleanup when manifest parsing or validation fails.
- Fixed `--untrust-plugin` for entry-point package refs with dotless versions.
- Expanded early headless-mode detection to equals-form inputs, watch/admin commands, and stdin flows, allowing CLI use without PyQt6.
- Report entry-point discovery failures to the diagnostics log instead of silently hiding plugin metadata errors.
- Pruned removed source paths from watch-mode state so re-dropped files with the same name can be processed again.
- Serialized batch-history updates with a cross-platform lock and quarantined corrupt history before recovery.
- Kept Close, Sleep, and Shutdown completion actions scoped to the current run instead of persisting them across sessions.
- Validated watch-folder profile paths, rejected duplicate or overlapping destinations, preserved output-picker cancellation, and surfaced deleted presets before a run.
- Made duplicate-review skip actions keep the same “Skip this file” label before and after toggling.
- Exposed full plugin SHA-256 digests in trust-inventory rows and tooltips while retaining compact hash-prefix display.
- Corrected plugin-trust and batch-history review summaries to say “needs review” for a single item.
- Made shell-integration previews use Windows `%1`, Linux desktop-entry `%F`, or macOS Automator `"$@"` arguments according to the active platform.
- Scoped the Windows shell integration command to image files instead of the wildcard all-file association, while uninstalling legacy wildcard keys too.
- Added a shared modal-dialog cleanup path so management and duplicate-review dialogs release their Qt objects after `exec()`.
- Moved plugin trust inventory discovery and SHA-256 computation off the dialog thread with close-time interruption handling.
- Normalized sentence-case UI copy, fixed the non-recursive scan status and singular failure message, and removed a dead duplicate-review tooltip assignment.
- Added regression coverage for cache reuse and clearing, sidecar-history hashes, CLI deduplication, and HEIC/RAW input roundtrips.
- Preserved UTF-8 and significant whitespace in `--stdin-files` and `--stdin-null` path streams.
- Cached source C2PA marker detection in the opened-image metadata path to avoid duplicate scans.
- Clarified that `--max-memory` reports a warning threshold and does not throttle worker submissions.
- Completed CLI progress events with `file_start` and animated-source `file_done` records.
- Guarded CLI and GUI size summaries against files disappearing between scan and use.
- Rejected CLI flag combinations that would otherwise be silently ignored by watch, in-place, or stdin modes.
- Expanded `--output` and `--report` user-home paths consistently with CLI inputs.
- Limited watch-mode retries to transient filesystem error numbers instead of retrying permanent failures.
- Reported missing `imagehash` as an unavailable deduplication dependency instead of an empty result.
- Made multi-root file selections fall back to the first selected parent instead of crashing on `commonpath`.
- Reported clipboard image-save failures in the GUI instead of attempting to stat a missing temp file.
- Restored visible progress-bar text and made the per-file elapsed timer track active conversions.
- Excluded an open pause interval from GUI batch wall-time summaries when stopping or finishing while paused.
- Unified dialog geometry with the named application settings store and configured matching Qt app identity.
- Shut down the opt-in update-check thread safely before the main window is destroyed.
- Replaced unsafe conversion-thread termination on close with a hidden finishing state that closes after the executor exits.
- Converted dynamic GUI copy to stable Qt translation templates with post-translation formatting, including progress, dialogs, titles, and command previews.
- Normalized recent source-directory keys for case-insensitive deduplication and ignored malformed recent-directory settings.
- Validated scan filters and maximum file size before mutating the summary and progress panels.
- Restored same-format review warnings for JPEG, PNG, and WebP inputs in Auto output mode.

## [v3.6.0] — 2026-07-10

### Added

- **Batch editing layer** (folded in from the retired ImageForge project) — per-image adjustments and effects applied across the whole batch, alpha-preserving, and composable with the existing resize/canvas/watermark pipeline:
  - Adjustments: `--brightness`, `--contrast`, `--saturation` (−100..100), `--sharpness` (0..100 unsharp mask), `--blur` (0..20 px Gaussian), `--hue` (0..360°).
  - Tonal toggles: `--grayscale`, `--sepia`, `--invert`.
  - Effects: `--vignette`, `--grain` (film noise), `--tint COLOR@STRENGTH` (multiply-blend colour cast).
  - Framing: `--border` width + `--border-color`.
  - `--adjust-preset` one-shot looks (`vivid`, `muted`, `bw`, `vintage`, `cold`, `warm`); numeric flags stack additively on the preset, boolean toggles OR together.
  - `--social` size presets (`instagram-post`, `instagram-story`, `facebook-cover`, `facebook-header`, `x-header`, `youtube-thumbnail`, `linkedin-banner`, `og-image`) that pad output to platform dimensions; an explicit `--canvas` overrides them.
- Editing operations apply on both the still and multi-frame/animated conversion paths.
- 22 new tests covering the editing helpers, argument parsing, preset stacking, social→canvas mapping, validation ranges, and an end-to-end convert.

### Notes

- ImageForge's interactive-only features (freehand canvas annotation, the before/after comparison slider) are intentionally not carried over — they don't map onto a headless batch converter.
- All new flags are classified `cli-only` in the parity matrix; GUI exposure is a follow-up.

## [v3.5.0] — 2026-07-09

### Changed

- **Reimagined batch workspace**: Reframed the main window around a clear Source → Output recipe → Batch summary workflow with a persistent action dock and supporting Activity panel.
- **Premium source experience**: Added a high-visibility drop surface, clearer local-first reassurance, recent-source access, aligned output routing, and progressive disclosure for input filters and advanced controls.
- **Contextual batch summary**: Replaced six always-visible zero cards with an intentional empty state, scan/readiness feedback, responsive statistics, dynamic “Convert N images” copy, semantic progress, and output actions.
- **Responsive composition**: Wide windows use the two-column workspace; compact windows stack the source/recipe and action surfaces while collapsing secondary controls to preserve reachability.
- **Unified icon and app identity**: Replaced platform-dependent action glyphs and legacy HEICShift package artwork with a consistent line-icon system and ImgConverter stacked-image mark.
- **Dialog hierarchy**: Standardized headers, inline status tones, empty states, human-readable labels, disabled-action explanations, and coherent actions across plugin trust, history, watch profiles, duplicate review, commands, and file-manager integration.
- **Activity hierarchy**: Moved diagnostics below the primary workflow, made the panel collapsible, clarified export labels, and retained searchable local details without competing with Scan and Convert.
- **Shared interaction system**: Strengthened focus rings, hover/pressed/disabled states, table selection, combo menus, sliders, splitters, validation fields, and progress tones across the main window and every dialog.
- **Consistent geometry**: Normalized every stylesheet corner radius to the 0/4/6/8/10/12px product scale and added a regression test that rejects drift back to pill or off-scale shapes.

### Fixed

- **Default and compact layout clipping**: Removed the unreachable fixed-width action rows and added an explicit responsive breakpoint with horizontal-scroll fallback for expanded expert controls.
- **Scan consistency**: Source, recipe, filter, and automation controls now lock during scanning so visible settings cannot drift away from the active scan result.
- **Stale scan invalidation**: Editing the source clears the old review and disables conversion until the new source is scanned.
- **Dependent-control restoration**: Resize and only-if-smaller inputs remain disabled after a busy cycle when their parent options are unchecked.
- **Truthful completion state**: Cancelled batches now report Stopped, partial failures report Partial failure, and Open Output is enabled only when the current batch produced output.
- **Truthful progress copy**: Completed-file feedback no longer claims a file is currently processing after its future has already finished.
- **Checkbox accessibility**: Restored native checked glyphs so checkbox state is never communicated by color alone.
- **Validation accessibility**: Source/output/size errors now use semantic validation properties with screen-reader descriptions and clear consistently on edit.
- **Command discoverability**: Added a visible More entry point and normal Close/Open controls while removing hidden application shortcuts.

### Added

- **Six GUI and packaging regression tests**: Responsive reflow, dependent-state restoration, semantic summary mirroring, shortcut absence, native checkbox rendering, and packaged multiprocessing startup coverage. 192 total tests.

## [v3.4.3] — 2026-07-01

### Fixed

- **P0 data loss: only-if-smaller + in-place**: The only-if-smaller check now runs BEFORE the in-place `os.replace`, preventing irrecoverable source file deletion when the output didn't meet the size threshold.
- **Same-format skip guard**: Now correctly re-encodes when `only_if_smaller_pct` or `quality_mode` is set, instead of incorrectly skipping.
- **Image handle leaks**: Tone-map and sRGB/ICC conversion paths now close the old image before replacing.
- **Binary search best-fit**: `_binary_search_quality` now tracks the actual best-fitting quality (highest q under target for target-kb, lowest q meeting PSNR/SSIMULACRA2 target) instead of always returning the last evaluated iteration.
- **Pause-time accounting**: Elapsed time, ETA, speed, and wall-time summary now correctly subtract paused time instead of counting it as conversion time.
- **WatchFolderDialog cleanup**: Dialog now stops the _RunNowWorker on close to prevent signal delivery to destroyed widgets.
- **Quality-mode mutual exclusivity**: `--target-kb`, `--target-psnr`, `--target-ssimulacra2` are now validated as mutually exclusive.
- **Prefix/suffix path traversal**: `--prefix` and `--suffix` reject path separators and `..` to prevent output directory escape.
- **HEIF handle leak**: `pillow_heif.open_heif()` handle now properly closed after bit-depth extraction.
- **Settings combo bounds**: Five combo boxes (resize mode, TIFF compression, AVIF codec, frames mode, tone map) now validate index bounds when restoring from QSettings.
- **Scan/convert guards**: Both `_scan` and `_convert` now have double-invocation guards to prevent command-palette bypass.
- **File drop stat safety**: `stat()` in file drop handler now tolerates files deleted between drop and stat.
- **--max-memory help text**: Corrected to say "warn" instead of "reduce workers" (warning only, no throttling).
- **--proof help text**: Corrected to say outputs are kept for inspection (not auto-cleaned).
- **Exit code constant**: `_install_deps` now returns `EXIT_DEP_MISSING` instead of magic number 3.

### Added

- **5 new regression tests**: in-place only-if-smaller source preservation (P0), template path-traversal guard, template absolute-path guard, conflicting quality-mode flag rejection, prefix/suffix path-separator rejection. 186 total.

## [v3.4.2] — 2026-07-01

### Fixed

- **WatchFolderDialog _run_now no longer blocks GUI**: One-shot conversion now runs in a background `QThread` with progress feedback.
- **Log filter debounced**: 250ms debounce timer prevents O(n) rebuilds on every keystroke during active conversion.
- **Log filter no-results feedback**: Shows "No log lines match" placeholder when filter matches nothing.
- **Window close timeout extended**: Worker wait increased from 3s to 10s with `terminate()` fallback for stuck conversions.
- **Source folder deletion detected**: When scan finds no files because the source folder was deleted, shows "Source folder no longer exists" instead of the generic "No supported files" message.
- **Quality-mode target warning**: Binary search now logs when the target was not achieved at the quality floor/ceiling.

### Added

- **F5/F6 keyboard shortcuts**: F5 scans source, F6 starts conversion. Documented in button tooltips.
- **Command palette border**: Frameless dialog now has a visible border and rounded corners.
- **Command palette type-to-search**: Typing while the command list is focused redirects keystrokes back to the search field.
- **Dialog geometry persistence**: All 6 dialogs remember their size and position across sessions via QSettings.
- **Plugin symlink rejection tests**: Two regression tests verifying symlink plugins are blocked on trust and load.
- **Preset import tests**: Malformed JSON, missing bundle key, empty preset, and valid bundle import tests.
- **CLI --proof test**: Verifies proof mode converts the requested subset and exits cleanly.

## [v3.4.1] — 2026-07-01

### Fixed

- **HEIC bit-depth extraction crash**: `HAS_HEIF` was referenced but never defined, causing every HEIC file to fail with a `NameError` during metadata extraction.
- **Tone-map HDR blackout on 8-bit images**: `_tone_map_hdr` always divided by 65535 due to checking `float64.itemsize` after cast; now checks original image mode.
- **SSIMULACRA2 crash on tiny images**: Images smaller than 8px now return 0.0 instead of crashing with an empty-scales error.
- **Thumbnail-to-wrong-row after sort**: Thumbnails are now matched by file path instead of integer index, so sorting the review table during thumbnail loading no longer assigns thumbnails to wrong files.
- **CPU priority never restored**: GUI conversion with `--cpu-priority low` now restores normal process priority when the batch finishes.
- **Elapsed timer during pause**: Per-file elapsed timer now stops when conversion is paused and resumes when unpaused.
- **Drag-out collision**: Same-named files in different subdirectories now map correctly in drag-out (full path key instead of filename-only).
- **Review table stale after format change**: Output and Est. Output columns now refresh when the format combo changes.
- **C2PA reader.close() compat**: Guarded with `hasattr` to avoid AttributeError on older c2pa-python versions.
- **Countdown cancel lambda**: Removed broken dead-code lambda that could corrupt a list if the disconnect/reconnect below it were ever removed.
- **_log_lines unbounded growth**: Capped to 5000 entries to match the log view's block limit.
- **Priority functions hardened**: `_set_process_priority_low()` and `_restore_process_priority()` now catch OSError on both platforms.
- **Stale version in module docstring**: Updated from v3.3.4 to match APP_VERSION.

### Added

- **Escape to cancel**: Pressing Escape cancels the active conversion.
- **Review table format refresh**: Changing the output format now updates Output and Est. Output columns in the review table.
- **Scan guard**: Blocks scan-during-conversion via internal guard.
- **Accessibility improvements**: Accessible names for log_view, progress_bar, log_filter_edit. Thumbnail column header now says "Preview" instead of blank.
- **9 new regression tests**: SSIMULACRA2 edge cases, _estimate_output_size, zero-byte file, 1x1 pixel conversion, --target-ssimulacra2 validation.

## [v3.4.0] — 2026-07-01

### Added

- **SSIMULACRA2 quality targeting**: `--target-ssimulacra2 SCORE` binary-searches quality to hit a minimum SSIMULACRA2 perceptual score vs source. Optional `ssimulacra2>=0.3` dep.
- **Thumbnail preview column**: Scan review table shows 48px thumbnails loaded lazily via QThread. Decode failures show a blank cell.
- **Per-file elapsed time indicator**: Progress bar shows elapsed time for files taking >2 seconds during conversion.
- **Estimated output size column**: Scan review table shows per-file estimated output size based on format.
- **Drag-out of converted files**: After conversion, drag files from the scan review table to other applications via `QMimeData.setUrls()`.
- **CPU priority option**: `--cpu-priority {normal,low}` sets BELOW_NORMAL (Windows) or nice(10) (Unix) for background batch conversion.
- **Log search/filter**: Filter bar above the activity log with Ctrl+F shortcut. Filters visible log lines as the user types.

### Fixed

- **C2PA SDK verification**: `_verify_c2pa_sdk()` now uses `reader.get_validation_state()` instead of the incorrect `reader.is_valid()` call, which was a Reader lifecycle property — not a manifest validation method — and silently returned `"not-verified"` for every C2PA-marked file.
- **Dependency floor warnings**: c2pa-python and watchdog are now included in `DEP_FLOORS`, so users with outdated versions get startup warnings instead of silent breakage.
- **Screen reader blank-line workaround**: Empty log lines now use a zero-width space so NVDA/JAWS announce "blank" instead of repeating the previous line.

### Changed

- **c2pa-python floor**: bumped from `>=0.6` to `>=0.35` across all manifests. The `>=0.6` floor allowed installing versions where the Reader API didn't exist.
- **watchdog floor**: bumped from `>=4.0` to `>=6.0` across all manifests. Aligns with the project's Python 3.10+ requirement.
- **PyQt6 floor**: bumped from `>=6.8` to `>=6.10` across all manifests. Brings Qt 6.9.1 (450+ bug fixes).
- **PyInstaller spec modernized**: `optimize=2`, `upx_exclude` for .pyd/Qt6 DLLs, dynamic `hiddenimports` for optional deps.
- **i18n scaffolding**: All 345 user-visible GUI strings wrapped with `self.tr()` for future Qt Linguist translation.
- **JPEG XL browser status**: README and GUI tooltip now mention Safari 17+, Chrome 145+ (flag), Firefox 152+ (Labs).
- **Privacy comparison**: README "Why ImgConverter?" table now highlights offline privacy advantage vs online converters.

## [v3.3.4] — 2026-06-28

### Added

- **Persistent batch session history**: Completed GUI and CLI batches now append redacted local history records with option summaries, counts, byte totals, failure counts, and report/support-bundle pointers. The GUI exposes a read-only Batch History dialog, and `--history` prints the same redacted history as JSON.

## [v3.3.3] — 2026-06-28

### Fixed

- **Entry-point plugin trust pinning**: Package entry-point plugins now store and verify a digest of installed module and distribution metadata files, so same-version package code changes are reported as changed and skipped until re-trusted.

## [v3.3.2] — 2026-06-28

### Fixed

- **SDK-only C2PA verification**: C2PA-marked sources now run provenance verification when `c2pa-python` is installed even if the `c2patool` binary is absent, while preserving the existing `c2patool` fallback.

## [v3.3.1] — 2026-06-27

### Fixed

- **Multi-frame ConvertOptions parity**: `--frames all` / `--frames animate` now routes through `ConvertOptions`, so quality, resize, compression, DPI, and metadata choices are honored consistently with single-frame conversion.

### Changed

- Drained `ROADMAP.md` to actionable-only state and kept true blockers in `Roadmap_Blocked.md`.
- Synced docs with local-build-only releases and Pillow-native QOI support.

## [v3.3.0] — 2026-06-19

### Improved

- **Premium workflow state polish**: The header workflow label now uses semantic visual tones for active, success, warning, and danger states instead of one static badge treatment.
- **Action hierarchy refinement**: Secondary actions now use a quieter visual role while destructive dialog actions use a distinct danger role, making the main Scan/Convert path easier to read.
- **Management dialog finish**: Plugin trust and watch-folder dialogs now show explicit empty states and clearer button roles.
- **Accessibility sync**: Live stat cards now update their accessible descriptions whenever scan/conversion counts change.
- **First-run trust copy**: The app subtitle now reinforces the local/private conversion model without adding clutter.

### Changed

- Watch-folder profile removal now follows the no-confirmation interaction rule: the profile is removed immediately and the dialog reports the result in-place.

## [v3.2.0] — 2026-06-19

### Fixed

- **Locale-independent disk-full detection**: `_on_file_done` no longer relies on English error message strings ("No space left", "not enough space") to detect full disks. A new `ConvertResult.error_code` field carries the OS errno from `OSError` exceptions, and the GUI checks `errno.ENOSPC` / `errno.EDQUOT` directly. Works on all Windows and Linux locales.
- **Non-blocking update check**: `_maybe_check_for_update` now runs the network call in a background `QThread` instead of blocking the main Qt event loop. Slow DNS or unreachable GitHub no longer freeze the GUI on startup.
- **ITaskbarList3 IID was wrong**: The COM IID bytes for `ITaskbarList3` were incorrect, causing `CoCreateInstance` to silently fail on every Windows session. Taskbar progress (green bar during conversion) now actually works on Windows 7+.
- **Dedup hash double-resize removed**: `_dedup_scan` no longer pre-resizes images to 8x8 before calling `imagehash.average_hash`, which already handles its own resize. Eliminates false-positive duplicate matches from destroyed spatial detail.
- **Thread-safe diagnostic log rotation**: `_diag_log` now holds a `threading.Lock` across the size-check → rename → write sequence, preventing concurrent worker threads from losing log lines during rotation.
- **Lossless WebP visible in Auto mode**: The lossless WebP checkbox is now shown when output format is Auto (not just WebP), since Auto can select WebP for transparent sources.

### Added

- 3 new tests for the `error_code` field on `ConvertResult`.

## [v3.1.1] — 2026-06-19

### Fixed

- **GPS zero-coordinate bug**: Google Photos sidecar GPS coordinates at latitude 0 (equator) or longitude 0 (prime meridian) were silently dropped due to Python truthiness check treating 0.0 as falsy.
- **Same-format skip guard missed `strip_fields`**: Selective metadata stripping (`--strip-gps`, `--strip-device`) was silently skipped when the input and output format matched and no other processing was requested.
- **HDR tone-map clipped to 8-bit before curve**: `_tone_map_hdr` converted 16-bit sources to 8-bit RGB before applying the tone-mapping curve, destroying the dynamic range the curve is meant to compress. Now normalizes from native bit depth using float64.
- **When-done countdown Cancel button non-functional**: The sleep/shutdown countdown dialog used `countdown.done(1)` for both timer expiry and Cancel click, making it impossible for users to abort the system action. Cancel now properly aborts.
- **O(n²) GUI stat counters**: `_on_file_done` recomputed ok/skip/fail/saved by scanning the full results list on every file completion. Replaced with incremental counters.
- **CLI queue state O(n) membership checks**: `done_paths` and `failed_paths` were lists checked with `in` operator. Converted to sets for O(1) lookups.
- **ffprobe looked up per-file**: `shutil.which("ffprobe")` was called inside the hot `convert_file` path for every file. Cached at module load like other external tools.
- **Variable shadow in canvas block**: Local `h` variable for hex parsing shadowed the image height `h` from the outer scope.
- **Watermark image file handle leak**: `Image.open(payload_path)` was not closed after `.convert("RGBA")`.
- **Update check fallback treated older versions as newer**: When `packaging` was unavailable, any version string different from the current was returned as "newer". Now uses tuple comparison as fallback.
- **Redundant app icon set in main()**: `app.setWindowIcon` was called twice with different icons; the second call overwrote the first. Removed the dead call.
- **Inline stat-value font sizes**: Hardcoded `font-size: 22px; font-weight: 700` in stat color overrides now uses the shared `_STAT_FONT` constant.
- **Disk-full detection robustness**: Added `[errno 28]` pattern match alongside the existing English string checks.

### Improved

- **Pillow 14 compatibility**: Test suite no longer uses deprecated `Image.getdata()` (removed in Pillow 14, 2027-10-15); uses `get_flattened_data` when available.
- **Duplicate import removed**: `from pathlib import Path` was imported twice.
- **Duplicate classifier removed**: `Programming Language :: Python :: 3.14` appeared twice in `pyproject.toml`.
- **CLI parity dict accuracy**: `--strip-metadata` GUI mapping now points to `meta_combo` (the actual control) instead of the hidden legacy `strip_meta_chk`.
- 2 new tests: same-format-with-strip-fields skip guard, auto-mode RGB→JPEG format selection.

## [v3.1.0] — 2026-06-16

### Audit hardening

- **Crash-safe state writes**: Plugin trust, watch profiles, CLI queue state, JSON reports, and sidecar-history files now use same-directory atomic writes to avoid torn JSON after interruption or disk errors.
- **Watch-profile schema guard**: Malformed `watch-profiles.json` entries are ignored or normalized instead of crashing the watch-folder dialog.
- **CLI completion safety**: `--when-done` now runs only after a clean batch; failures keep partial/total-failure exit codes and skip close/sleep/shutdown actions.
- **Shell integration quoting**: Linux `.desktop` entries now quote Python and script paths so installs under directories with spaces still route selected files correctly.
- **Watchdog race fix**: Watch mode now synchronizes pending filesystem events before conversion.
- **Output path fallback**: Preserve-structure conversion paths now fall back to the output root when a direct/shell-selected source is outside the supplied base directory.
- **Validation recovery**: The GUI max-file-size field now clears its error border when edited, matching source/output recovery behavior.
- **Export resilience**: GUI log and CSV exports now write atomically and show a recoverable workflow error instead of crashing on disk or permission failures.
- **First-run preset integrity**: Built-in preset seeding and Linux shell integration writes now use the shared atomic writer.

### UX/UI

- **Premium PyQt shell polish**: Reworked the first-run flow into a clearer source/output setup, visible workflow status, compact action bar, refined activity log placeholder, and cleaner Catppuccin surface layering.
- **True collapsed advanced controls**: Replaced the checkable `QGroupBox` that disabled advanced controls in-place with an explicit show/hide toggle, so dense expert controls no longer dominate the default workflow.
- **Primary workflow visibility**: Moved Scan/Convert/Paste/Open Output actions directly below source/output controls and moved optional input filters below the main conversion path.
- **State feedback polish**: Added workflow-state updates for invalid source, no clipboard image, no files found, disk-space block, conversion, stopping, completion, partial failure, and CSV-without-results states.
- **Interaction consistency**: Added focus styling, transparent label/checkbox rendering, compact directory buttons, stable stat cards, full settings freeze during conversion, and long-filename truncation in the progress bar.
- **Accessibility copy**: Added accessible names/descriptions for the workflow status, directory buttons, preset menu, advanced toggle, action buttons, and log/export controls.

### Security

- **Frozen executable install guard**: `--install-deps` now refuses to shell out through `sys.executable` when running from a packaged PyInstaller build, avoiding accidental app relaunch loops.
- **In-place recompress self-deletion fix**: Guard `src.unlink()` with `out_path.resolve() != src.resolve()` to prevent deleting the output when input/output paths resolve to the same file.
- **`--install-deps` no longer escalates to `--break-system-packages`**: PEP 668 system Python is never mutated; users are told to use a virtualenv instead.
- **Plugin loader no longer pollutes `sys.path`**: Removed the `sys.path.append(plugin_dir)` that let trusted plugins shadow stdlib modules. `importlib.util.spec_from_file_location` already has the full path.

### Fixed

- **Backend flag now controls conversion**: `--backend vips` now reaches the conversion path instead of only printing a warning, with validation that blocks unsupported metadata and transform combinations.
- **Process-pool plugin guard**: `--use-processes` now fails early when trusted plugins are loaded, because plugin decoder/encoder registries are in-process state and child workers cannot safely inherit them on all platforms.
- **Max-file-size validation**: `--max-file-size` and the GUI scan guard now reject zero or negative size limits instead of treating them as valid filters.
- **Resume queue correctness**: Skipped files are now recorded as completed in interrupted CLI queue state, so `--resume` does not revisit files already classified as skipped.
- **Packaging dependency floor sync**: The conda-forge recipe now matches the `Pillow>=12.2.0` security floor enforced by requirements and pyproject metadata.
- **In-place same-extension safety**: Same-format in-place processing now atomically replaces the source path without treating it as an output collision or deleting the finished file, and `--skip-existing` no longer skips the source itself.
- **Template collision paths**: Filename-template collisions now keep suffixed outputs inside the intended template subdirectory instead of falling back to the output root.
- **CLI value validation**: Invalid worker counts, quality ranges, resize/canvas specs, max-file-size values, DPI, AVIF speed, and quality-target constraints now fail early with clear input errors.
- **High-bit-depth HEIC → AVIF warning corrected**: AVIF output no longer claims 10/12-bit preservation through Pillow's 8-bit AVIF encoder; users are warned to use JPEG XL when high bit depth must survive.
- **Dependency onboarding docs now match runtime behavior**: README and working notes now describe explicit installation via `pip install -r requirements.txt` or opt-in `--install-deps`; startup no longer claims silent auto-install behavior.
- **Shell integration now accepts selected files**: `--files PATH...` handles one or more file selections directly, Windows file context menus route through `--files %*`, Linux desktop actions use `%F`, and directory context menus still use `--input`.
- **File handle leak on EXIF transpose**: The pre-transpose image handle is now explicitly closed, preventing Windows file-lock issues during in-place rename.
- **Canvas paste preserves alpha**: `_apply_canvas` now uses `mask=img` for RGBA/LA/PA sources so transparency isn't replaced by the canvas background.
- **CLI batch crash guard**: `fut.result()` in the CLI loop is now wrapped in try/except so a single file's `MemoryError` doesn't abort the entire batch without a summary.
- **Sidecar-history no longer crashes on deleted source**: In-place mode's `_file_sha256(result.src)` now checks `result.src_deleted` before hashing.
- **Same-format skip guard completeness**: The "no processing needed" check now accounts for watermark, canvas, tone-map, DPI, ICC override, and template. JPEG→JPEG with a watermark is no longer silently skipped.
- **AVIF output validation tolerance**: Codec chroma padding (±1 pixel) no longer triggers spurious "Output size mismatch" errors.
- **Done handler respects in-place mode**: Output directory controls stay disabled after conversion when in-place mode is active.
- **Watch mode full feature parity**: `_watch_directory` now passes all 30+ `convert_file` kwargs (watermark, canvas, tone-map, DPI, ICC, recompress, etc.) using keyword arguments instead of fragile positional args.
- **`--backend vips` warning**: Users are now warned that the vips backend is experimental and skips metadata, resize, watermark, and all advanced options.
- **numpy graceful error**: `--tone-map` and `--target-psnr` now raise a clear `RuntimeError` instead of crashing with `ImportError` when numpy is missing.
- **HEIC bit-depth cached**: `_open_image` now extracts HEIC bit-depth once, eliminating a redundant `pillow_heif.open_heif()` call per AVIF/JXL output.
- **Lazy frame iteration**: Per-frame export in `_convert_animated_or_sequence` no longer materializes all frames into RAM at once.
- **Cache hash progress**: `--use-cache` now prints progress (`[cache] checking N/M...`) during the pre-conversion hash pass.
- Removed `codex-branding` comments from source code.

### Improved

- **Accessibility regression guard**: Disabled and secondary stylesheet states now use AA-readable token pairs; tests verify readable Catppuccin contrast, focus selectors for interactive controls, and accessible names/descriptions on primary GUI widgets.
- **Bare except logging**: Critical `except Exception: pass` blocks (HEIF security, queue save/load, cache persist, depth/HDR detection) now log to `_diag_log` or `result.warnings` for discoverability.
- **`convert_file` decomposition**: Extracted XMP sidecar, Live Photo pairing, depth-map, and HDR gain-map detection into `_run_sidecar_hooks()`.
- **PyQt6 deferred for CLI**: CLI mode (`--input`, `--version`, `--install-deps`, etc.) no longer requires PyQt6 to be installed. GUI mode still requires it and prints a clear error if missing.

### Added

- **Backend capability report**: `--backend-info` now prints a structured Pillow/vips capability matrix, with optional `--backend-benchmark PATH` timing output for a single image.
- **Redacted support bundle export**: The GUI and CLI can now write a diagnostic zip with app/platform/dependency/tool status, plugin trust inventory, settings schema, and recent redacted logs without including source images.
- **GUI plugin trust manager**: The main window now exposes a Plugins dialog that lists plugin path, trust status, hash prefix, and reason without importing plugin code, with Trust/Untrust actions backed by the hash manifest.
- **Unsigned release trust artifacts**: CI builds now emit per-binary SHA-256, dependency manifest, SBOM JSON, provenance JSON, and release-level `SHA256SUMS` so unsigned PyInstaller downloads can be verified.
- **Metadata/provenance integrity reports**: Conversion results, GUI CSV export, and CLI JSON reports now include before/after presence for EXIF, ICC, XMP, IPTC, MakerNotes, and C2PA, with warnings when requested metadata preservation drops detected fields.
- **Plugin registry shapes are live**: Trusted plugin `register()` returns now populate decoder, encoder, and storage registries; plugin decoders join scans, plugin encoders can write custom formats, and storage schemes appear in support summaries.
- **Versioned advanced presets**: Presets now normalize legacy GUI keys and CLI-shaped keys through one schema (`schema_version: 2`), covering template, AVIF codec/speed, watermark, canvas, scan filters, quality targets, sidecars, and metadata options in both GUI and CLI paths.
- **GUI scan filters for advanced presets**: Advanced controls now include exclude patterns and max input file size, matching `--exclude` and `--max-file-size`.
- **CLI / GUI / README parity guard**: `build_cli_parity_matrix()` now generates the parser-to-GUI/docs matrix and tests require every long CLI flag to be classified and documented when user-facing.
- Version badge in README.
- 16 new tests: in-place mode (3), skip guard completeness (4), strip-metadata verification, canvas alpha preservation (2), queue persistence (2), multi-frame export, plus associated imports.

- Bumped dependency floors: `Pillow>=12.2.0`, `pillow-heif>=1.4.0` to close the latest Pillow PSD tile-extents advisory plus the documented libheif/libjxl/LibRaw CVE floor.
- Plugin loading is now default-deny unless a plugin file's SHA-256 is recorded in `~/.imgconverter/plugins/trusted-plugins.json`; changed or symlinked plugins are skipped.
- **Path traversal fix**: Template-generated absolute paths are now rejected; output paths that escape the dest dir are flattened. Prevents writing to arbitrary filesystem locations.
- Fixed jpegtran temp file leak on timeout (`.jpegtran.tmp` files left on disk).
- Canvas parser now rejects zero and negative dimensions (previously crashed with `ZeroDivisionError`).

### Fixed

- Fixed all remaining `heicshift` references in CHANGELOG.md (8 occurrences in v2.9.0/v3.0.0 entries).
- Fixed fallback app icon showing old "H" letter instead of "I" for ImgConverter.
- Added `multiprocessing.freeze_support()` to entry point for PyInstaller `--use-processes` on Windows.
- **GUI hang fix**: `ConvertWorker.run()` now catches exceptions from `fut.result()` so one file's crash doesn't prevent `finished_all` from firing. Previously, a deleted source file mid-conversion would freeze the GUI permanently.
- **convert_file crash guard**: `src.stat()` moved inside try block so a missing source file produces a failed result instead of an unhandled exception.
- **Grid collision fix**: `png_lossy_chk` no longer overlaps `canvas_bg_edit` in the Advanced Options layout (both were at row 5, cols 2-3).
- `png_lossy` checkbox state now persisted across app restarts.
- `_restore_state` no longer crashes on corrupt QSettings values (bare `int()` calls replaced with `_safe_int()` helper).
- Watch mode no longer leaks an unused `ThreadPoolExecutor` (pool was created but never submitted to).
- `--max-file-size 0B` now correctly treated as "skip all files" instead of "skip nothing" (truthiness fix).
- Source/output/format controls now disabled during conversion to prevent confusing state drift.
- `#stopBtn` now has `:pressed` and `:disabled` stylesheet states for proper visual feedback.
- Preset menu now dynamically refreshes on open (picks up user presets added at runtime).
- ExifTool availability now logged on GUI startup (was CLI-only).
- 11 additional controls gained accessible names for screen readers.
- Added tooltips to Export Log and Clear log buttons.
- Recursive scan excludes now prune matching directories, so patterns such as `cache/**` skip everything underneath.

- **Secure temp files**: Atomic writes in in-place mode now use `tempfile.mkstemp()` for unpredictable paths (was deterministic `.imgconverter.tmp` suffix — symlink race on multi-user systems).
- **Thread-safe stop flag**: `ConvertWorker._stop` replaced with `threading.Event` for correctness under free-threaded Python (3.13t+).
- **Disk-full auto-stop**: Batch conversion detects `[Errno 28]` / "No space left" mid-batch and halts remaining files instead of failing serially.
- **All-files-failed escalation**: When 100% of files fail, shows a `QMessageBox.warning` dialog and uses Critical tray icon instead of silent Information toast.
- **PEP 668 warning**: `--install-deps` now warns before escalating to `--break-system-packages`, suggesting virtualenv.
- **Advanced Options collapsed by default**: The 16-control Advanced group is hidden behind an explicit show/hide toggle on first launch. State persisted across sessions.

### Added

- **GUI parity with CLI v3.0.0 features**: All `convert_file()` parameters are now accessible from both CLI and GUI. New "Advanced Options" panel with controls for: output filename template, DPI override, AVIF encoding speed (0-10), multi-frame handling (first/all/animate), HDR tone mapping, ICC profile override, watermark, canvas resize with background, XMP sidecar emit, lossless JPEG recompression, only-if-smaller guard, and target file size.
- `--avif-speed N` CLI flag (0-10) for controlling AVIF encoding speed/quality tradeoff (was hardcoded to 6).
- `--avif-codec {auto,aom,rav1e,svt}` CLI flag + GUI combo for AVIF encoder selection. SVT-AV1 is dramatically faster.
- `--png-lossy` CLI flag + GUI checkbox for lossy PNG optimization via pngquant (50-80% size reduction).
- `--max-file-size SIZE` CLI flag to skip files larger than threshold (e.g. `500MB`, `2GB`). Prevents OOM on huge images.
- **Clipboard paste**: Paste Clipboard button saves clipboard QImage to temp PNG and feeds to pipeline.
- **BigTIFF**: TIFF output auto-detects when estimated raw size exceeds 4 GB and sets `big_tiff=True`.
- **Lazy numpy**: moved from required to optional dependency; imported inside `_tone_map_hdr()` and `_psnr()` only.
- **Screen reader announcements**: `QAccessibleAnnouncementEvent` (Qt 6.8+) announces batch completion summary.
- GUI preset menu now shows user presets from `~/.imgconverter/presets/` alongside built-in presets.
- `--list-plugins`, `--trust-plugin`, and `--untrust-plugin` manage the local plugin trust manifest without loading plugin code.
- 30 new tests in `test_features.py` covering CLI parsing, presets, watermark, canvas, tone-map, quality targeting, DPI, ICC, recompress, BigTIFF, multi-frame, and scan exclude patterns.

## [v3.0.0] — 2026-05-17

Major release. Bundles 14 Next-tier features and 6 Later-tier architectural items
the entire roadmap "Now" tier already shipped in v2.9.0.

### Pipeline (new flags)

- `--watch` + `--watch-interval SEC` — folder watch mode, polling-based, debounced
- `--frames {first,all,animate}` — multi-frame source handling (animated WebP / AVIF / GIF / APNG / multi-page TIFF / HEIC sequences)
- `--recompress` — pixel-lossless JPEG → JPEG via `jpegoptim` / `jpegtran` fast-path
- `--target-kb N` — binary-search quality to hit a target output size
- `--target-psnr DB` — binary-search quality to hit a minimum PSNR vs source
- `--only-if-smaller PCT` — discard re-encoded output when not meaningfully smaller
- `--tone-map {none,reinhard,hable,clip}` — HDR tone mapping for PQ / HLG / wide-gamut sources
- `--icc PROFILE` — embed a chosen ICC profile (`sRGB` built-in or path to `.icc`)
- `--xmp-sidecar` — emit `<output>.xmp` next to converted file (darktable convention)
- `--dpi N` — set output DPI tag for JPEG / PNG / TIFF
- `--watermark SPEC` — text or PNG overlay with 9 positions + opacity
- `--canvas WxH` + `--canvas-bg COLOR` — pad to fixed canvas with background fill
- `--use-cache` + `--clear-cache` — content-hash cache at `~/.cache/imgconverter/seen.sqlite`
- `--resume` — pick up where a Ctrl-C / power-cycle left off (queue state at `~/.cache/imgconverter/queue.json`)
- `--use-processes` — `ProcessPoolExecutor` for GIL-bound interpreters
- `--backend {pillow,vips}` — opt-in libvips streaming backend for huge images
- `--verify-quality` — post-conversion butteraugli / ffmpeg-quality-metrics check
- `--sidecar-history` — write `<output>.imgconverter.json` with full preset for reproducibility
- `--register-shell` / `--unregister-shell` — Windows Explorer menu / Linux `.desktop` integration

### Format wins

- **Lossless JPEG → JXL transcoding** — pillow_jxl's bit-exact reconstruction, ~20% size reduction
- **Wide-gamut / 10-bit HEIC → JXL preservation** — detects source `bit_depth` and passes through; AVIF outputs warn because Pillow's AVIF encoder is 8-bit.

### Extensibility

- **Plugin system** — `~/.imgconverter/plugins/*.py` auto-loaded at startup; PLUGINS.md documents Decoder / Encoder / Storage shapes
- **conda-forge recipe** at `packaging/conda-forge/meta.yaml`
- **Multi-platform installer stubs** at `packaging/installers/` (MSI / DMG / .deb / .rpm / AppImage)

### Diagnostics

- Free-threaded Python detection (`sys._is_gil_enabled`) surfaced in CLI dep banner
- ffprobe cross-decoder validation when on PATH (second opinion on the saved file)

### Deferred (see ROADMAP.md "Deferred" section for the why)

macOS native ImageIO path, GPU codec hooks, multi-encoder AVIF shootout,
HTJ2K via OpenJPH, Apple ProRAW tone-map, SVG/PDF/PSD/XCF/EXR input,
Pyodide WASM build. Each needs external infrastructure (signing cert,
GPU, macOS host, encoder binary) that a code-only pass can't conjure;
they remain `[ ]` on the roadmap until a contributor with the right
setup picks them up.

## [v2.9.0] — 2026-05-17

The roadmap's "Now" tier — 24 items shipped against a 2026-05-17 plan.

### Security & correctness

- **Pinned dependency floors** (`requirements.txt` + `pyproject.toml`) close CVE-2025-48379, CVE-2024-28219, CVE-2025-29482, CVE-2024-41311, CVE-2024-11403/11498, CVE-2026-28231.
- **`--install-deps` subcommand** replaces the silent runtime `_bootstrap()` pip-install. New `_warn_below_floor()` flags older-than-floor dep versions on startup.
- **libheif memory cap** wired via `pillow_heif.set_security_limits()` — hostile HEIC/AVIF inputs can no longer OOM the host.
- **Symlink loop guard** in `scan_directory` — recursive scans no longer hang on symlink-to-ancestor.
- **Output verification** now re-decodes the saved file and asserts dimensions match the source (catches truncated encodes).
- **HEIC orientation regression tests** — fixture-based round-trip guarantees no double-rotation (the canonical IM #1232 / sharp #4384 / Pillow #9294 bug class).
- **ICC-aware CMYK→RGB conversion** when writing JPEG from CMYK source with an embedded ICC profile (closes the Display P3 color-shift complaint).

### Metadata fidelity

- **ExifTool tag-copy pass** after every save when `exiftool` is on `PATH` — recovers MakerNotes, GPS sub-IFDs, IPTC, sidecar XMP that Pillow drops. `--no-exiftool` opts out.
- **Live Photo `.HEIC` + `.MOV` pairing** — sibling motion file is copied alongside the converted still.
- **HEIC depth-map preservation** — Portrait-mode depth + iPhone Pro ProRAW depth emitted as `.depth.png` sidecars.
- **ISO 21496-1 HDR gain-map detection** — when source HEIC carries an Adaptive HDR gain map, the original is archived as `.gainmap.heic` alongside the SDR output. Full transcoding awaits libheif support.

### Format coverage

- **AVIF output explicitly routed through Pillow 11.3 native** (libaom/dav1d). `HAS_AVIF` guard + CLI dep-missing exit code mirror the JXL pattern.

### CLI & automation

- **`--template STR`** filename-template language with tokens `{stem} {ext} {fmt} {src_dir} {rel_dir} {width} {height} {date[:FMT]} {seq[:###]}`.
- **`--report PATH`** writes a structured JSON report (summary + per-file array) for CI / Ansible / cron pipelines.
- **`--preset NAME`** loads a JSON preset from `~/.imgconverter/presets/`; **`--list-presets`** dumps available. Built-in presets seeded on first launch.
- **`--exclude PATTERN`** glob filter (repeatable).
- **Structured exit-code matrix**: `0` OK · `1` partial · `2` input · `3` dep-missing · `4` disk-full · `5` cancelled · `6` total failure. README has the table.

### Distribution & hygiene

- **`pyproject.toml`** with `imgconverter = imgconverter:main` entry-point and `[dev]` / `[all]` extras.
- **CI smoke-test stage** — `{ubuntu, windows, macos} × {py3.11, py3.12}` runs `pytest` (19 tests, including format round-trips for all 6 output formats + orientation regression) before the PyInstaller `build` job.
- **`--collect-all pillow_heif`** in PyInstaller args closes the libheif binary-collection gotcha.
- **`CONTRIBUTING.md`** documents branch protection, release recipe, and code style.

### Accessibility & diagnostics

- **14 primary controls** got `setAccessibleName` + `setAccessibleDescription` + `setStatusTip` (screen reader / JAWS / NVDA / VoiceOver / Orca friendly).
- **Persistent diagnostic log** at `~/.cache/imgconverter/imgconverter.log`, 5 MB ceiling + one rotated backup. CLI invocations + GUI startup + update-check hits captured for support cases.
- **QSettings schema versioning** (`SETTINGS_SCHEMA = 2`) + one-shot migration on launch.
- **Opt-in GitHub release update check** with 24-hour cooldown (off by default).

### Bug fixes

- Fixed pre-existing **syntax error** on `from PyQt6.QtGui import (, QIcon` (line 119) — `imgconverter.py` would not parse against `python -m ast`.
- Fixed missing `from pathlib import Path` import before its use at line 15 (`_branding_icon_path`).
- Fixed CHANGELOG `%Y->-` artifact from a prior automated commit.

## [v2.8.0] - 2026-03-17

- Added: Live scan feedback with per-directory progress, status bar updates, and pulsing progress bar
- Fixed: XMP metadata for AVIF/JXL, UI scaling for diverse screen sizes
- Added: JPEG XL output, CLI full parity, progress counters, sorted scans
- Added: AVIF output, CSV export, drag & drop files, CLI parity flags, wall-clock time
- Added: JPEG/PNG input support — universal cross-format converter
- Added: CLI mode, disk space check, strip metadata, auto-open output, title bar file count, resize guard, better warnings, stats color reset, dependency version logging
- Added: Atomic writes, output validation, dark title bar, presets, smart option visibility, log context menu, overlap guard, speed stats
- Added: Image resize, filename prefix/suffix, progressive JPEG, lossless WebP, recent dirs, dark scrollbars
- Added: Drag & drop, format filter, skip existing, EXIF auto-rotate, ETA progress, tray notifications, log export, PyInstaller CI/CD

## Roadmap archive — 2026-08-10 — ROADMAP.md

<details>
<summary>Original roadmap snapshot</summary>

```markdown
# ImgConverter Roadmap

**Current version:** v3.7.0 (released 2026-08-03) · **Roadmap revision:** 2026-08-03

## Working Rules

- Keep `ROADMAP.md` actionable-only. Do not store completed items here.
- Move true blockers to `Roadmap_Blocked.md`.
- When a blocker is resolved, move it back here and implement it in priority order.
- Record completed work in `CHANGELOG.md` and git history.

## Deep-Audit Backlog (2026-07-16)

Findings from a five-agent deep audit of v3.6.0. Every item below was verified
reachable against the current source before being listed (high-false-positive
areas were re-checked; rejected suspicions are not listed). Line numbers refer
to `imgconverter.py` at commit `53fb9a3`.

### P1 — Broken flagship behavior / security

### P2 — Correctness / reliability

### P3 — Edge cases, polish, maintainability

### Audited and found sound (do not re-chase)

Verified non-issues this pass: subprocess calls are all list-form/shell=False (no injection); `_write_text_atomic` is a correct atomic pattern; template/prefix path-traversal guards hold; plugin symlink/hash pinning works as documented (except items above); c2pa-python SDK path already uses `Reader.try_create` + `get_validation_state()` (the researched `is_valid()` claim was fixed in v3.4.0); QSettings bool/combo restores are range-checked; pause/stop deadlock, countdown escape routes, log growth caps, stale-scan guards, dedup-dialog escape semantics all correct; stylesheet colors flow from CAT tokens.

## Research-Driven Additions

Research pass completed 2026-08-08. These are net-new items after comparison
with the live source, this roadmap, and `Roadmap_Blocked.md`. See the matching
RD identifiers in `RESEARCH.md`.

### P0

_No new P0 item is justified by this research pass._

### P1

### P2

### P3
```

</details>
