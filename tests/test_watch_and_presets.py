"""Watch folders, --proof, folder runs, presets and the conversion cache."""
import errno
import json
import os
import shutil
import sqlite3
import sys
import time as real_time

import pytest
from PIL import Image

import imgconverter
from imgconverter import (
    ConvertOptions,
    EXIT_CANCELLED,
    EXIT_INPUT_ERROR,
    EXIT_OK,
    _build_parser,
    _run_cli,
)


@pytest.fixture(autouse=True)
def private_state(monkeypatch, tmp_path):
    for name in ("HASH_CACHE_PATH", "WATCH_STATE_PATH", "QUEUE_STATE_PATH", "BATCH_JOURNAL_PATH"):
        monkeypatch.setattr(imgconverter, name, tmp_path / "state" / f"{name.lower()}.db")
    # A Recycle Bin of our own: the real one is slow and keeps the test photos.
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()

    def to_bin(path):
        target = bin_folder / f"{len(list(bin_folder.iterdir()))}-{path.name}"
        shutil.move(path, target)
        return True, target

    monkeypatch.setattr(imgconverter, "_move_to_trash", to_bin)
    return bin_folder


def photo(path, size=(400, 300), color=(200, 60, 60)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def size_of(path):
    with Image.open(path) as img:
        return img.size


def cli(*argv):
    with pytest.raises(SystemExit) as stopped:
        _run_cli(_build_parser().parse_args(["--no-exiftool", *map(str, argv)]))
    return stopped.value.code


class Rounds:
    """Stands in for the time module: each sleep runs the next step, then Ctrl-C."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.skipped = 0.0

    def __getattr__(self, name):
        return getattr(real_time, name)

    def monotonic(self):
        return real_time.monotonic() + self.skipped

    def sleep(self, seconds):
        self.skipped += seconds
        if not self.steps:
            raise KeyboardInterrupt
        step = self.steps.pop(0)
        if step:
            step()


@pytest.fixture
def watch(monkeypatch):
    """Run watch mode for some rounds, listing the folder on every round."""
    def run(folder, *argv, steps=(), rounds=4, events=False):
        clock = Rounds([*steps, *[None] * rounds])
        monkeypatch.setattr(imgconverter, "time", clock)
        if not events:
            monkeypatch.setitem(sys.modules, "watchdog.observers", None)
        args = _build_parser().parse_args(
            ["--input", str(folder), "--watch", "--watch-interval", "1", "--no-exiftool", *map(str, argv)])
        output = folder if args.in_place else folder.parent / "out"
        mode, _, value = (args.resize or "none:0").partition(":")
        code = imgconverter._watch_directory(args, folder, output, mode, int(value))
        monkeypatch.setattr(imgconverter, "time", real_time)
        assert code == EXIT_CANCELLED
    return run


HALF = ("--in-place", "--resize", "scale:50")


# Watch: never convert the app's own output


def test_three_starts_shrink_an_in_place_photo_once(tmp_path, watch, capsys):
    image = photo(tmp_path / "in" / "photo.jpg")
    for _start in range(3):
        watch(tmp_path / "in", *HALF)
    assert size_of(image) == (200, 150)
    assert capsys.readouterr().out.count("[watch] OK") == 1


def test_new_name_after_conversion_is_not_converted_again(tmp_path, watch):
    folder = tmp_path / "in"
    photo(folder / "a.png")
    watch(folder, *HALF, "--format", "jpeg")
    (folder / "a.jpg").rename(folder / "holiday.jpg")
    shutil.copy2(folder / "holiday.jpg", folder / "holiday copy.jpg")
    watch(folder, *HALF, "--format", "jpeg")
    assert sorted(p.name for p in folder.iterdir()) == ["holiday copy.jpg", "holiday.jpg"]
    assert size_of(folder / "holiday.jpg") == size_of(folder / "holiday copy.jpg") == (200, 150)


def test_watching_the_parent_folder_later_leaves_converted_photos_alone(tmp_path, watch):
    image = photo(tmp_path / "in" / "trip" / "photo.jpg")
    watch(tmp_path / "in" / "trip", *HALF)
    watch(tmp_path / "in", *HALF)
    assert size_of(image) == (200, 150)


def test_crash_right_after_publishing_does_not_shrink_twice(tmp_path, watch, monkeypatch):
    image = photo(tmp_path / "in" / "photo.jpg")

    def power_cut(*_args):
        raise SystemExit("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(imgconverter._WatchRecords, "remember", power_cut)
        with pytest.raises(SystemExit, match="power cut"):
            watch(tmp_path / "in", *HALF)
    assert size_of(image) == (200, 150)
    watch(tmp_path / "in", *HALF)
    assert size_of(image) == (200, 150)


def test_converted_photo_edited_later_is_left_alone_with_a_message(tmp_path, watch, capsys):
    image = photo(tmp_path / "in" / "photo.jpg")
    watch(tmp_path / "in", *HALF)
    photo(image, size=(160, 120), color=(0, 90, 200))
    watch(tmp_path / "in", *HALF)
    assert size_of(image) == (160, 120)
    assert capsys.readouterr().out.count("SKIP photo.jpg: it was converted here before") == 1


def test_same_name_arriving_again_after_a_delete_is_converted(tmp_path, watch):
    image = photo(tmp_path / "in" / "photo.jpg")
    watch(tmp_path / "in", *HALF, steps=[
        None, None, image.unlink, None, lambda: photo(image, size=(800, 600)),
    ])
    assert size_of(image) == (400, 300)


@pytest.mark.parametrize("damage", ["rubbish", "newer"])
def test_lost_record_leaves_the_photos_in_the_folder_alone(tmp_path, watch, capsys, damage):
    folder = tmp_path / "in"
    old = photo(folder / "old.jpg")
    watch(folder, *HALF)
    if damage == "rubbish":
        imgconverter.WATCH_STATE_PATH.write_bytes(b"not a database" * 100)
    else:
        with sqlite3.connect(imgconverter.WATCH_STATE_PATH) as db:
            db.execute("UPDATE imgconverter_meta SET value = '999'")
        db.close()
    for start in range(2):
        watch(folder, *HALF, steps=[None, lambda: photo(folder / f"new{start}.jpg")])
    assert size_of(old) == (200, 150)
    assert size_of(folder / "new0.jpg") == size_of(folder / "new1.jpg") == (200, 150)
    assert "1 files already in the folder are left alone" in capsys.readouterr().out


def test_record_that_cannot_be_saved_stops_the_conversion(tmp_path, watch, monkeypatch, capsys):
    image = photo(tmp_path / "in" / "photo.jpg")

    def refuse(_self, _statement, _values):
        raise OSError(errno.EAGAIN, "the record of converted photos couldn't be saved (locked)")

    monkeypatch.setattr(imgconverter._WatchRecords, "_save", refuse)
    watch(tmp_path / "in", *HALF)
    assert size_of(image) == (400, 300)
    assert "couldn't be saved" in capsys.readouterr().out


def test_restart_with_an_output_folder_makes_no_duplicates(tmp_path, watch):
    photo(tmp_path / "in" / "photo.png")
    for _start in range(2):
        watch(tmp_path / "in", "--format", "jpeg")
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["photo.jpg"]


def test_run_now_converts_an_in_place_profile_once(tmp_path):
    image = photo(tmp_path / "in" / "photo.jpg")
    counts = []
    for _click in range(3):
        opts = ConvertOptions(in_place=True, resize_mode="scale", resize_value=50)
        worker = imgconverter._RunNowWorker(tmp_path / "in", tmp_path / "in" / "converted", opts)
        worker.finished_run.connect(lambda *result: counts.append(result))
        worker.run()
    assert counts == [(1, 0, 0, ""), (0, 0, 0, ""), (0, 0, 0, "")]
    assert size_of(image) == (200, 150)


# Watch: slow, edited and recreated files


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file locks")
@pytest.mark.parametrize("share", [0, 1], ids=["locked", "still being written"])
def test_file_in_use_is_converted_once_it_is_free(tmp_path, watch, capsys, share):
    import ctypes
    from ctypes import wintypes

    image = photo(tmp_path / "in" / "photo.png")
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.CreateFileW(str(image), 0xC0000000, share, None, 3, 0, None)
    assert handle != wintypes.HANDLE(-1).value
    out = tmp_path / "out" / "photo.jpg"
    checked = []

    def release():
        checked.append(out.exists())
        kernel32.CloseHandle(handle)

    # Longer than the three tries a broken photo gets.
    watch(tmp_path / "in", "--format", "jpeg", steps=[None] * 40 + [release], rounds=80)
    assert checked == [False]
    assert out.exists()
    printed = capsys.readouterr().out
    assert "FAIL photo.png" in printed and "retry 5 in" in printed


def test_half_copied_photo_is_converted_when_the_copy_finishes(tmp_path, watch, capsys):
    whole = photo(tmp_path / "whole.jpg", size=(800, 600)).read_bytes()
    image = tmp_path / "in" / "photo.jpg"
    image.parent.mkdir()
    image.write_bytes(whole[: len(whole) // 2])
    out = tmp_path / "out" / "photo.png"
    checked = []

    def finish():
        checked.append(out.exists())
        image.write_bytes(whole)

    watch(tmp_path / "in", "--format", "png", steps=[None] * 30 + [finish])
    assert checked == [False]
    assert size_of(out) == (800, 600)
    assert "trying again when the file changes" in capsys.readouterr().out


def test_edited_source_is_converted_again(tmp_path, watch):
    image = photo(tmp_path / "in" / "photo.png")
    watch(tmp_path / "in", "--format", "jpeg", "--skip-existing", steps=[
        None, None, (tmp_path / "out" / "photo.jpg").unlink, lambda: photo(image, size=(40, 30)),
    ])
    assert size_of(tmp_path / "out" / "photo.jpg") == (40, 30)


def test_new_file_size_that_keeps_changing_waits(tmp_path, watch):
    image = photo(tmp_path / "in" / "photo.bmp")
    out = tmp_path / "out" / "photo.png"
    seen = []

    def grow():
        seen.append(out.exists())
        with image.open("ab") as fp:
            fp.write(b"\0" * 10)

    watch(tmp_path / "in", "--format", "png", steps=[grow] * 6)
    assert seen == [False] * 6
    assert out.exists()


@pytest.mark.parametrize("events", [False, True], ids=["polling", "file events"])
def test_deleted_and_recreated_folder_is_watched_again(tmp_path, watch, capsys, events):
    if events:
        pytest.importorskip("watchdog")
    folder = tmp_path / "in"
    photo(folder / "first.png")

    def settle(step=None):
        def run():
            if step:
                step()
            real_time.sleep(0.4 if events else 0)
        return run

    def recreate():
        for _try in range(50):  # Windows frees the name once the last handle is closed
            try:
                photo(folder / "second.png")
                return
            except OSError:
                real_time.sleep(0.05)
        raise AssertionError("the folder couldn't be created again")

    watch(folder, "--format", "jpeg", events=events, steps=[
        settle(), settle(), settle(lambda: shutil.rmtree(folder)), settle(),
        settle(recreate), settle(), settle(), settle(lambda: photo(folder / "third.png")),
        settle(), settle(),
    ])
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["first.jpg", "second.jpg", "third.jpg"]
    printed = capsys.readouterr().out
    assert "is gone or can't be reached" in printed
    assert "is back" in printed


def test_file_events_that_stop_are_replaced_by_listing_the_folder(tmp_path, watch, monkeypatch, capsys):
    pytest.importorskip("watchdog")
    from watchdog.observers import Observer

    folder = tmp_path / "in"
    folder.mkdir()
    started = []
    real_start = Observer.start

    def start_and_die(self):
        real_start(self)
        started.append(self)

    monkeypatch.setattr(Observer, "start", start_and_die)
    watch(folder, "--format", "jpeg", events=True, steps=[
        None, lambda: started[0].stop(), lambda: started[0].join(5), None,
        lambda: photo(folder / "photo.png"),
    ])
    assert (tmp_path / "out" / "photo.jpg").exists()
    assert "Listing the folder every round instead" in capsys.readouterr().out


def test_ctrl_c_during_a_conversion_finishes_and_records_it(tmp_path, watch, monkeypatch):
    photo(tmp_path / "in" / "photo.png")
    real_wait, pressed = imgconverter.wait_for_futures, []

    def ctrl_c_once(futures, timeout):
        if not pressed:
            pressed.append(True)
            raise KeyboardInterrupt
        return real_wait(futures, timeout)

    monkeypatch.setattr(imgconverter, "wait_for_futures", ctrl_c_once)
    watch(tmp_path / "in", "--format", "jpeg")
    assert pressed
    watch(tmp_path / "in", "--format", "jpeg")
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["photo.jpg"]


# --proof, folder runs and empty scans


def test_proof_with_in_place_is_refused_and_touches_nothing(tmp_path, capsys):
    for name in ("a.png", "b.png", "c.png"):
        photo(tmp_path / "in" / name)
    before = {p.name: p.read_bytes() for p in (tmp_path / "in").iterdir()}
    assert cli("--input", tmp_path / "in", "--in-place", "--proof", 2, "--format", "jpeg") == 2
    assert "--proof cannot be combined with --in-place" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in (tmp_path / "in").iterdir()} == before


def test_proof_of_an_in_place_preset_keeps_the_originals(tmp_path, monkeypatch):
    image = photo(tmp_path / "in" / "a.png")
    before = image.read_bytes()
    monkeypatch.setattr(imgconverter, "load_preset", lambda _name: {"format": "jpeg", "in_place": True})
    monkeypatch.setattr(imgconverter.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "proof"))
    assert cli("--input", tmp_path / "in", "--preset", "p", "--proof", 1) == EXIT_OK
    assert image.read_bytes() == before
    assert (tmp_path / "proof" / "a.jpg").exists()


def test_in_place_converts_a_whole_folder(tmp_path, private_state):
    photo(tmp_path / "photos" / "a.png")
    photo(tmp_path / "photos" / "trip" / "b.png")
    assert cli("--input", tmp_path / "photos", "--in-place", "--format", "jpeg") == EXIT_OK
    found = sorted(p.relative_to(tmp_path / "photos").as_posix()
                   for p in (tmp_path / "photos").rglob("*.*"))
    assert found == ["a.jpg", "trip/b.jpg"]
    assert len(list(private_state.iterdir())) == 2


def test_nothing_to_convert_is_an_error(tmp_path, capsys):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "notes.txt").write_text("hello")
    assert cli("--input", tmp_path / "in") == EXIT_INPUT_ERROR
    assert "No supported files found" in capsys.readouterr().err


def test_output_folder_equal_to_the_input_folder_is_explained(tmp_path, capsys):
    photo(tmp_path / "in" / "a.png")
    for extra in ([], ["--watch"]):
        assert cli("--input", tmp_path / "in", "--output", tmp_path / "in", *extra) == EXIT_INPUT_ERROR
        assert "The output folder is the input folder" in capsys.readouterr().err


# Presets: typed flags win, the rest comes from the preset


def with_preset(preset, *argv):
    args = _build_parser().parse_args(["--input", "x", *argv])
    imgconverter._apply_preset_to_args(args, preset)
    return args


def test_typed_flags_beat_the_preset():
    preset = {"format": "jpeg", "quality": 80, "workers": 3, "resize_enabled": True,
              "resize": "max_dim:1000", "recursive": True, "exclude": "*.tmp", "png_level": 9}
    args = with_preset(preset, "-f", "webp", "-q", "60", "--no-recursive", "--exclude", "raw/*",
                       "--resize", "scale:50")
    assert (args.format, args.quality, args.recursive) == ("webp", 60, False)
    assert (args.exclude, args.resize) == (["raw/*"], "scale:50")
    assert (args.workers, args.png_level) == (3, 9)


def test_flag_typed_with_its_default_value_still_wins():
    args = with_preset({"format": "jpeg", "quality": 80}, "--format", "auto", "--quality", "92")
    assert (args.format, args.quality) == ("auto", 92)


def test_typed_resize_survives_a_preset_with_resizing_off():
    assert with_preset({"resize_enabled": False}, "--resize", "scale:50").resize == "scale:50"
    assert with_preset({"resize_enabled": False}).resize is None


@pytest.mark.parametrize("typed, preset, gone", [
    (["--quality", "60"], {"target_kb": 200}, ["target_kb"]),
    (["--quality", "60"], {"lossless": True}, ["lossless"]),
    (["--target-kb", "90"], {"target_psnr": 40}, ["target_psnr"]),
    (["--output", "o"], {"in_place": True}, ["in_place"]),
    (["--watch"], {"use_cache": True, "dry_run": True}, ["use_cache", "dry_run"]),
    (["--social", "instagram-post"], {"canvas": "10x10"}, ["canvas"]),
])
def test_typed_flag_switches_off_preset_settings_that_cancel_it(typed, preset, gone):
    args = with_preset(preset, *typed)
    assert not any(getattr(args, name) for name in gone)
    assert imgconverter._validate_cli_args(args) == []


def test_preset_edits_and_privacy_choices_reach_the_command_line():
    args = with_preset({
        "brightness": 12, "contrast": -5, "saturation": 7, "sharpness": 20, "blur": 1.5, "hue": 90,
        "grayscale": True, "sepia": True, "invert": True, "vignette": 30, "grain": 4,
        "tint": "#ff0000@20", "border_width": 6, "border_color": "#00ff00",
        "strip_gps": True, "strip_device": True, "max_decoded_bytes": "300MB",
    }, "--contrast", "9")
    opts = imgconverter._build_convert_options(args)
    assert (opts.brightness, opts.contrast, opts.saturation, opts.sharpness) == (12, 9, 7, 20)
    assert (opts.blur, opts.hue, opts.vignette, opts.grain) == (1.5, 90, 30, 4)
    assert opts.grayscale and opts.sepia and opts.invert
    assert (opts.tint, opts.border_width, opts.border_color) == ("#ff0000@20", 6, "#00ff00")
    assert opts.strip_fields == {"gps", "device"}
    assert opts.max_decoded_bytes == 300 * 1024 * 1024


def test_same_conversion_gets_the_same_recipe_whatever_its_speed(tmp_path):
    def recipe(*argv):
        args = _build_parser().parse_args(["--input", "x", *argv])
        return imgconverter._cli_recipe_hash(args, tmp_path, "none", 0)

    assert recipe() == recipe("--workers", "2", "--format", "auto")
    assert recipe() != recipe("--quality", "70")


# --use-cache


def test_deleted_output_is_made_again_with_the_cache_on(tmp_path, capsys):
    source, out = tmp_path / "in", tmp_path / "out"
    photo(source / "a.png")
    photo(source / "b.png", color=(0, 0, 200))
    argv = ("--input", source, "--output", out, "--format", "jpeg", "--use-cache")
    assert cli(*argv) == EXIT_OK
    shutil.rmtree(out)
    assert cli(*argv) == EXIT_OK
    assert sorted(p.name for p in out.iterdir()) == ["a.jpg", "b.jpg"]
    (out / "b.jpg").write_bytes(b"cut short")
    capsys.readouterr()
    assert cli(*argv) == EXIT_OK
    assert "[cache] skipping 1 files" in capsys.readouterr().out
    assert len(list(out.iterdir())) == 3


def test_deleted_output_of_a_duplicate_photo_is_made_again(tmp_path):
    source, out = tmp_path / "in", tmp_path / "out"
    photo(source / "a.png")
    shutil.copy2(source / "a.png", source / "twin.png")
    argv = ("--input", source, "--output", out, "--format", "jpeg", "--use-cache")
    assert cli(*argv) == EXIT_OK
    (out / "twin.jpg").unlink()
    assert cli(*argv) == EXIT_OK
    assert sorted(p.name for p in out.iterdir()) == ["a.jpg", "twin.jpg"]


def test_cache_keeps_an_in_place_photo_from_shrinking_twice(tmp_path):
    image = photo(tmp_path / "in" / "photo.jpg")
    for _run in range(3):
        assert cli("--input", tmp_path / "in", *HALF, "--use-cache") == EXIT_OK
    assert size_of(image) == (200, 150)


def test_old_cache_rows_without_an_output_are_dropped():
    path = imgconverter.HASH_CACHE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE seen (src_hash TEXT, preset_hash TEXT, dst_hash TEXT,"
                   " dst_size INTEGER, ts INTEGER, PRIMARY KEY (src_hash, preset_hash))")
    db.close()
    cache = imgconverter._open_hash_cache()
    tables = {row[0] for row in cache.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    cache.close()
    assert tables == {"imgconverter_meta", "converted"}


def test_resume_with_everything_done_exits_cleanly(tmp_path, capsys):
    photo(tmp_path / "in" / "a.png")
    argv = ("--input", tmp_path / "in", "--output", tmp_path / "out", "--format", "jpeg")
    assert cli(*argv) == EXIT_OK
    assert imgconverter._load_batch_journal(imgconverter._batch_journals()[0])["files"]
    assert cli(*argv, "--resume") == EXIT_OK
    assert "Nothing left to resume" in capsys.readouterr().out
    assert os.listdir(tmp_path / "out") == ["a.jpg"]


@pytest.mark.parametrize("output_format", ["jpeg", "png"], ids=["same name", "new name"])
def test_resume_does_not_convert_in_place_photos_twice(tmp_path, output_format):
    folder = tmp_path / "in"
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        photo(folder / name)
    argv = ("--input", folder, *HALF, "--format", output_format, "--workers", 1)
    assert cli(*argv) == EXIT_OK
    photo(folder / "late.jpg")
    assert cli(*argv, "--resume") == EXIT_OK
    assert len(list(folder.iterdir())) == 4
    assert {size_of(path) for path in folder.iterdir()} == {(200, 150)}


@pytest.mark.parametrize("output_format", ["jpeg", "png"], ids=["same name", "new name"])
def test_resume_after_a_kill_between_publishing_and_noting_it(tmp_path, monkeypatch, output_format):
    folder = tmp_path / "in"
    photo(folder / "a.jpg")
    argv = ("--input", folder, *HALF, "--format", output_format, "--workers", 1)

    class Killed(BaseException):
        pass

    def killed(*_args, **_kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(imgconverter, "_settle_source", killed)
        with pytest.raises(Killed):
            _run_cli(_build_parser().parse_args(["--no-exiftool", *map(str, argv)]))
    imgconverter._OPEN_JOURNALS.popitem()[1].close()  # the end of the process would do this
    before = sorted((path.name, size_of(path)) for path in folder.iterdir())
    cli(*argv, "--resume")
    assert sorted((path.name, size_of(path)) for path in folder.iterdir()) == before


# The same folder, seen differently

def test_folder_typed_in_another_way_makes_no_duplicates(tmp_path, watch):
    photo(tmp_path / "in" / "a.bmp")
    watch(tmp_path / "in")
    again = [tmp_path / "in" / "x" / ".."]
    if os.name == "nt":
        again.append(type(tmp_path)(str(tmp_path / "in").upper()))
    for folder in again:
        parser = _build_parser()
        args = parser.parse_args(["--input", str(folder), "--watch", "--watch-interval", "1", "--no-exiftool"])
        first = parser.parse_args(["--input", str(tmp_path / "in"), "--watch", "--no-exiftool"])
        assert (imgconverter._cli_recipe_hash(args, folder.parent / "out", "none", 0)
                == imgconverter._cli_recipe_hash(first, tmp_path / "out", "none", 0)) or ".." in str(folder)
        watch(folder)
    assert [path.name for path in (tmp_path / "out").iterdir()] == ["a.jpg"]


def test_new_photos_in_a_recreated_subfolder_are_converted(tmp_path, watch, capsys):
    folder = tmp_path / "in"
    card = folder / "DCIM"
    photo(card / "a.jpg")

    def new_card():
        photo(card / "a.jpg", size=(200, 100), color=(0, 90, 200))

    watch(folder, *HALF, "--recursive", steps=[
        None, None, None, lambda: shutil.rmtree(card), None, new_card], rounds=5)
    assert size_of(card / "a.jpg") == (100, 50)
    assert "SKIP" not in capsys.readouterr().out


def test_new_photos_in_a_replaced_folder_are_converted(tmp_path, watch, capsys):
    folder = tmp_path / "in"
    photo(folder / "a.jpg")

    def replace_folder():
        folder.rename(tmp_path / "old")
        photo(folder / "a.jpg", size=(200, 100), color=(0, 90, 200))

    watch(folder, *HALF, steps=[None, None, None, replace_folder], rounds=5)
    assert size_of(folder / "a.jpg") == (100, 50)
    assert "SKIP" not in capsys.readouterr().out


def test_companion_files_are_not_converted_in_place(tmp_path, watch, monkeypatch):
    """A depth map saved beside a converted portrait belongs to the app, too."""
    folder = tmp_path / "in"
    photo(folder / "a.bmp")

    def write_depth(src, out_path, meta, result, *_args, **_more):
        imgconverter._write_companion(
            out_path.with_suffix(".depth.png"),
            lambda path: Image.new("L", (40, 30)).save(path, "PNG"), result, "depth: saved")

    monkeypatch.setattr(imgconverter, "_run_sidecar_hooks", write_depth)
    watch(folder, "--in-place", "--format", "jpeg", rounds=8)
    assert sorted(path.name for path in folder.iterdir()) == ["a.depth.png", "a.jpg"]


@pytest.mark.parametrize("typed, preset, wins", [
    (["--quality", "50"], {"recompress": True}, "quality"),
    (["--recompress"], {"target_kb": 200}, "recompress"),
])
def test_quality_and_lossless_recompress_replace_each_other(typed, preset, wins):
    args = _build_parser().parse_args(typed)
    imgconverter._apply_preset_to_args(args, preset)
    assert bool(args.recompress) is (wins == "recompress")
    assert not args.target_kb


def test_only_settings_that_change_the_picture_count(tmp_path, monkeypatch):
    def recipe(*typed):
        args = _build_parser().parse_args(["--input", str(tmp_path), *typed])
        return imgconverter._cli_recipe_hash(args, tmp_path / "out", "none", 0)

    plain = recipe()
    assert recipe("--max-pixels", "90000000") == plain == recipe("--quality", "92")
    assert recipe("--quality", "50") != plain and recipe("--sepia") != plain
    build = imgconverter._build_parser

    def next_version():
        parser = build()
        parser.add_argument("--new-option", default="usual")
        return parser

    monkeypatch.setattr(imgconverter, "_build_parser", next_version)
    monkeypatch.setitem(globals(), "_build_parser", next_version)
    assert recipe() == plain and recipe("--new-option", "other") != plain
