"""Whole batches through the window: drop, paste, convert, cancel and undo."""
import json
import os
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")

from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl  # noqa: E402
from PyQt6.QtGui import QDropEvent, QImage  # noqa: E402

import imgconverter  # noqa: E402


@pytest.fixture
def window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(imgconverter.MainWindow, "_play_completion_sound", lambda self: None)
    monkeypatch.setattr(imgconverter, "USER_CACHE_DIR", tmp_path / "cache")
    win = imgconverter.MainWindow()
    yield win
    win._worker and win._worker.wait(10000)
    win._undo_worker and win._undo_worker.wait(10000)
    win.close()


@pytest.fixture
def clipboard(monkeypatch):
    """A clipboard for the test, so the user's own is never read or changed."""
    class Clipboard:
        mime = QMimeData()

        def mimeData(self):
            return self.mime

        def image(self):
            return QImage(self.mime.imageData()) if self.mime.hasImage() else QImage()

    board = Clipboard()
    monkeypatch.setattr(imgconverter.QApplication, "clipboard", lambda: board)
    return board


def photos(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for number, name in enumerate(names):
        path = folder / name
        Image.effect_noise((60 + number, 40), 80).convert("RGB").save(path)
        paths.append(path)
    return paths


def as_mime(paths) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    return mime


def drop(window, paths, action=Qt.DropAction.CopyAction) -> QDropEvent:
    mime = as_mime(paths)
    event = QDropEvent(
        QPointF(20, 20), Qt.DropAction.CopyAction | Qt.DropAction.MoveAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    event.setDropAction(action)
    window.dropEvent(event)
    return event


def convert(window, qtbot, fmt="webp"):
    window.fmt_combo.setCurrentIndex(window._fmt_values.index(fmt))
    assert window.convert_btn.isEnabled()
    window.convert_btn.click()
    finish(window, qtbot)


def finish(window, qtbot):
    qtbot.waitUntil(
        lambda: window.scan_btn.isEnabled() and not window._work_running(), timeout=60000,
    )


def pictures(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir()) if path.is_file()}


# ── drop and paste ──

def test_three_dropped_files_are_converted(window, qtbot, tmp_path):
    files = photos(tmp_path / "in", "a.png", "b.jpg", "c.png")

    drop(window, files)
    assert window.convert_btn.text() == "Convert 3 images"
    convert(window, qtbot)

    assert sorted(p.name for p in (tmp_path / "in" / "converted").iterdir()) == [
        "a.webp", "b.webp", "c.webp",
    ]


def test_three_pasted_files_are_converted(window, qtbot, tmp_path, clipboard):
    files = photos(tmp_path / "in", "a.png", "b.jpg", "c.png")
    clipboard.mime = as_mime(files)

    window.paste_btn.click()
    convert(window, qtbot)

    assert sorted(p.name for p in (tmp_path / "in" / "converted").iterdir()) == [
        "a.webp", "b.webp", "c.webp",
    ]


def test_a_pasted_picture_goes_to_pictures(window, qtbot, tmp_path, clipboard, monkeypatch):
    monkeypatch.setattr(imgconverter, "_pictures_dir", lambda: tmp_path / "Pictures")
    picture = QImage(30, 20, QImage.Format.Format_RGB32)
    picture.fill(0xFF336699)
    clipboard.mime = QMimeData()
    clipboard.mime.setImageData(picture)
    window.inplace_chk.setChecked(True)

    window.paste_btn.click()
    convert(window, qtbot)

    [output] = (tmp_path / "Pictures").iterdir()
    with Image.open(output) as written:
        assert written.format == "WEBP" and written.size == (30, 20)


def test_a_second_drop_replaces_the_first(window, qtbot, tmp_path):
    drop(window, photos(tmp_path / "one", "a.png"))
    drop(window, photos(tmp_path / "two", "b.png", "c.png"))
    convert(window, qtbot)

    assert not (tmp_path / "one" / "converted").exists()
    assert len(list((tmp_path / "two" / "converted").iterdir())) == 2


def test_a_second_drop_keeps_the_first_thumbnail_thread_until_it_ends(
    window, qtbot, tmp_path, monkeypatch,
):
    release = threading.Event()

    def slow(self):
        release.wait(30)

    monkeypatch.setattr(imgconverter._ThumbnailLoader, "run", slow)
    drop(window, photos(tmp_path / "one", "a.png"))
    first = window._thumb_loader
    drop(window, photos(tmp_path / "two", "b.png"))

    # Qt aborts the process when the last reference to a running thread goes.
    assert first.isRunning() and first._stop
    assert first in window._old_loaders
    release.set()
    assert first.wait(5000)


def test_a_long_review_list_fills_in_chunks_and_loads_only_visible_thumbnails(
    window, qtbot, tmp_path, monkeypatch,
):
    asked = []
    monkeypatch.setattr(
        imgconverter._ThumbnailLoader, "want", lambda self, files: asked.append(list(files)),
    )
    source = tmp_path / "in"
    source.mkdir()
    files = []
    for number in range(1000):
        path = source / f"{number:04d}.png"
        path.write_bytes(b"x" * ((number * 7919) % 5000))
        files.append(path)
    window.show()
    window._review_toggle.setChecked(True)
    window._populate_review_table(files)
    table = window._review_table

    assert table.item(0, 1) is not None
    assert table.item(999, 1) is None  # the rest waits for the event loop
    qtbot.waitUntil(lambda: table.isSortingEnabled() and bool(asked), timeout=10000)
    assert 0 < len(asked[-1]) <= 20

    table.sortItems(3)
    sizes = [table.item(row, 3).data(Qt.ItemDataRole.UserRole) for row in range(table.rowCount())]
    assert sizes == sorted(sizes)
    assert table.item(0, 3).text() == "0.0 B" and table.item(999, 3).text().endswith("KB")


def test_quality_targets_checks_and_json_reports_work_from_the_window(window, tmp_path, monkeypatch):
    window.target_kb_spin.setValue(300)
    window.target_psnr_spin.setValue(42)
    assert window.target_kb_spin.value() == 0  # one target at a time, as on the command line
    assert window._gui_quality_mode() == ("target-psnr", 42.0)

    imgconverter._apply_preset_to_gui_controls(window, {"target_ssimulacra2": 80, "verify_quality": True})
    assert window._gui_quality_mode() == ("target-ssimulacra2", 80.0)
    assert window.target_psnr_spin.value() == 0
    assert window.verify_quality_chk.isChecked()

    monkeypatch.setattr(imgconverter, "_verify_quality", lambda src, dst: "butteraugli: 1.2")
    worker = imgconverter.ConvertWorker([], tmp_path / "out", imgconverter.ConvertOptions(fmt="png"))
    worker.verify_quality = True
    source = tmp_path / "v.bmp"
    Image.new("RGB", (8, 8)).save(source)
    assert "verify: butteraugli: 1.2" in worker._convert_one(source, 1).warnings

    target = tmp_path / "report.json"
    monkeypatch.setattr(
        imgconverter.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), "JSON Files (*.json)"),
    )
    window._results = [imgconverter.ConvertResult(
        src=tmp_path / "a.png", dst=tmp_path / "out" / "a.jpg",
        success=True, size_before=100, size_after=40, elapsed=0.5,
    )]
    window._export_csv()
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["schema_version"] == imgconverter.REPORT_SCHEMA_VERSION
    assert report["summary"]["ok"] == 1
    assert report["files"][0]["size_out"] == 40


def test_compare_shows_both_sizes_with_a_divider_one_zoom_and_live_quality(window, qtbot, tmp_path):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QApplication

    source = tmp_path / "noise.png"
    Image.frombytes("RGB", (96, 64), os.urandom(96 * 64 * 3)).save(source)
    window.fmt_combo.setCurrentIndex(window._fmt_values.index("jpeg"))
    window.quality_slider.setValue(90)
    window._populate_review_table([source])
    window._compare_review_row(0)
    dialog = window._compare_dialog
    qtbot.waitUntil(lambda: dialog.view.after is not None and dialog.view.before is not None, timeout=20000)
    assert dialog.before_label.text().startswith("Before: ")
    assert dialog.after_label.text().startswith("After (JPEG): ")
    first_size = dialog.last_result.size_after

    view = dialog.view
    width, middle = view.width(), view.height() // 2
    qtbot.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(width // 2, middle))
    qtbot.mouseMove(view, QPoint(width // 4, middle))
    qtbot.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(width // 4, middle))
    assert view.divider == pytest.approx(0.25, abs=0.01)

    QApplication.sendEvent(view, QWheelEvent(
        QPointF(width * 0.75, middle), QPointF(width * 0.75, middle), QPoint(), QPoint(0, 240),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
    ))
    assert view.zoom > 1.5  # one zoom draws both sides
    grab = QPoint(width * 3 // 4, middle)
    qtbot.mousePress(view, Qt.MouseButton.LeftButton, pos=grab)
    qtbot.mouseMove(view, grab + QPoint(30, 20))
    qtbot.mouseRelease(view, Qt.MouseButton.LeftButton, pos=grab + QPoint(30, 20))
    assert view.pan != QPointF(0, 0) and view.divider == pytest.approx(0.25, abs=0.01)

    dialog.quality_slider.setValue(10)
    qtbot.waitUntil(lambda: dialog.last_result.size_after < first_size, timeout=20000)
    dialog.close()


def test_finding_similar_images_ends_its_thread_before_deleting_it(
    window, qtbot, tmp_path, monkeypatch,
):
    class LateWorker(imgconverter._DedupWorker):
        def run(self):
            super().run()
            time.sleep(0.5)  # the result arrives while the thread still runs

    monkeypatch.setattr(imgconverter, "_DedupWorker", LateWorker)
    drop(window, photos(tmp_path / "in", "a.png", "b.png"))
    window._check_duplicates()
    worker = window._dedup_worker
    running_when_deleted = []
    monkeypatch.setattr(
        worker, "deleteLater", lambda: running_when_deleted.append(worker.isRunning()),
    )
    qtbot.waitUntil(lambda: window._dedup_worker is None, timeout=10000)
    assert running_when_deleted == [False]


def test_closing_waits_for_a_profile_that_runs(window, qtbot, tmp_path):
    source = tmp_path / "in"
    photos(source, *(f"{number}.png" for number in range(30)))
    run = imgconverter._RunNowWorker(
        source, tmp_path / "out", imgconverter.ConvertOptions(fmt="webp"), parent=window,
    )
    with qtbot.waitSignal(run.progress, timeout=10000):
        run.start()
    window.close()
    assert run.isFinished()
    assert len(list((tmp_path / "out").iterdir())) < 30


def test_typing_another_source_still_clears_the_batch(window, tmp_path):
    drop(window, photos(tmp_path / "in", "a.png"))
    window.src_edit.setText(str(tmp_path))
    assert window._scan_result is None
    assert not window.convert_btn.isEnabled()


def test_a_dragged_file_is_never_taken_as_a_move(window, tmp_path):
    # Explorer deletes the dragged files when the target says it moved them.
    event = drop(window, photos(tmp_path / "in", "a.png"), Qt.DropAction.MoveAction)
    assert event.isAccepted()
    assert event.dropAction() == Qt.DropAction.CopyAction


def test_a_link_next_to_a_file_is_ignored(window, tmp_path):
    [photo] = photos(tmp_path / "in", "a.png")
    mime = as_mime([photo])
    mime.setUrls([QUrl("https://example.com/a.png"), *mime.urls()])
    assert imgconverter._local_paths(mime) == [photo]


# ── output folder ──

def test_the_output_follows_the_source_until_one_is_picked(window, tmp_path):
    window.src_edit.setText(str(tmp_path / "one"))
    assert window.dst_edit.text() == str(tmp_path / "one" / "converted")
    window.src_edit.setText(str(tmp_path / "two"))
    assert window.dst_edit.text() == str(tmp_path / "two" / "converted")

    window.dst_edit.setText(str(tmp_path / "mine"))
    window.src_edit.setText(str(tmp_path / "three"))
    assert window.dst_edit.text() == str(tmp_path / "mine")


def test_avif_encoders_pillow_lacks_are_greyed_out_and_not_restored(window, qtbot, monkeypatch):
    monkeypatch.setattr(imgconverter, "_avif_encoders", lambda: ("aom",))
    again = imgconverter.MainWindow()
    qtbot.addWidget(again)
    model = again.avif_codec_combo.model()
    assert [model.item(i).isEnabled() for i in range(4)] == [True, True, False, False]
    again.settings.setValue("avif_codec", 3)
    notes = []
    monkeypatch.setattr(imgconverter.MainWindow, "_log", lambda self, message: notes.append(message))
    third = imgconverter.MainWindow()
    qtbot.addWidget(third)
    assert third.avif_codec_combo.currentIndex() == 0
    assert any("svt" in note for note in notes)


@pytest.mark.parametrize("picked", [False, True])
def test_the_next_session_knows_whether_the_output_was_picked(window, qtbot, tmp_path, picked):
    window.src_edit.setText(str(tmp_path / "one"))
    if picked:
        window.dst_edit.setText(str(tmp_path / "mine"))
    window._save_state()

    again = imgconverter.MainWindow()
    qtbot.addWidget(again)
    again.src_edit.setText(str(tmp_path / "two"))
    expected = tmp_path / "mine" if picked else tmp_path / "two" / "converted"
    assert again.dst_edit.text() == str(expected)


# ── in place, undo and cancel ──

def test_undo_puts_an_in_place_batch_back(window, qtbot, tmp_path, fake_trash):
    folder = tmp_path / "in"
    # b.webp keeps its name, so its output takes the place of the original.
    files = photos(folder, "a.png", "b.webp", "c.jpg")
    before = pictures(folder)
    drop(window, files)
    window.inplace_chk.setChecked(True)
    window.resize_chk.setChecked(True)
    window.resize_combo.setCurrentIndex(1)
    window.resize_spin.setValue(50)
    convert(window, qtbot)

    after = pictures(folder)
    assert sorted(after) == ["a.webp", "b.webp", "c.webp"]
    assert after["b.webp"] != before["b.webp"]
    notice = window._notices["undo"]
    assert notice.label.text() == "3 images converted in place."
    assert not window.convert_btn.isEnabled()

    notice.action_btn.click()
    finish(window, qtbot)

    assert pictures(folder) == before
    assert sorted(pictures(fake_trash).values()) == sorted(after.values())
    assert "undo" not in window._notices
    assert window.convert_btn.isEnabled()


def test_undo_also_takes_back_companion_files_and_frames(window, qtbot, tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    frames = [Image.new("RGB", (20, 20), color) for color in ("red", "green", "blue")]
    frames[0].save(folder / "pages.tiff", save_all=True, append_images=frames[1:])
    before = pictures(folder)
    drop(window, [folder / "pages.tiff"])
    window.inplace_chk.setChecked(True)
    window.frames_combo.setCurrentIndex(1)
    convert(window, qtbot, "png")
    assert len(pictures(folder)) == 3

    window._notices["undo"].action_btn.click()
    finish(window, qtbot)
    assert pictures(folder) == before


def test_undo_says_when_an_original_left_the_bin(window, qtbot, tmp_path, fake_trash):
    folder = tmp_path / "in"
    files = photos(folder, "a.png", "b.png")
    drop(window, files)
    window.inplace_chk.setChecked(True)
    convert(window, qtbot)
    [gone] = fake_trash.glob("*a.png")
    gone.unlink()

    window._notices["undo"].action_btn.click()
    finish(window, qtbot)

    # The only copy of picture a is its output, so that has to stay.
    assert sorted(pictures(folder)) == ["a.webp", "b.png"]
    assert "a.png: the original isn't in the" in window.log_view.toPlainText()
    assert window.workflow_state.property("tone") == "warning"


def test_undo_keeps_a_new_file_that_took_the_name(tmp_path, fake_trash):
    [photo] = photos(tmp_path / "in", "a.png")
    result = imgconverter.convert_file(
        photo, photo.parent, opts=imgconverter.ConvertOptions(fmt="webp", in_place=True),
    )
    assert result.src_deleted
    photo.write_bytes(b"something new")

    done, note = imgconverter._undo_in_place(result)

    assert not done and note == "another file has its name now"
    assert photo.read_bytes() == b"something new"
    assert result.dst.exists() and result.src_trash_path.exists()


def test_undo_puts_the_new_picture_back_when_the_original_cant_return(
    tmp_path, fake_trash, monkeypatch,
):
    [photo] = photos(tmp_path / "in", "a.webp")
    result = imgconverter.convert_file(
        photo, photo.parent, opts=imgconverter.ConvertOptions(
            fmt="webp", in_place=True, resize_mode="scale", resize_value=50,
        ),
    )
    assert result.src_replaced
    new = photo.read_bytes()
    restore = imgconverter._restore_from_trash
    monkeypatch.setattr(
        imgconverter, "_restore_from_trash",
        lambda trashed, original: trashed != result.src_trash_path and restore(trashed, original),
    )

    done, note = imgconverter._undo_in_place(result)

    assert not done and note == "the original couldn't be put back"
    assert photo.read_bytes() == new


def test_a_new_batch_ends_the_offer_to_undo(window, qtbot, tmp_path):
    drop(window, photos(tmp_path / "in", "a.png"))
    window.inplace_chk.setChecked(True)
    convert(window, qtbot)
    assert "undo" in window._notices

    window.inplace_chk.setChecked(False)
    drop(window, photos(tmp_path / "other", "b.png"))
    convert(window, qtbot)
    assert "undo" not in window._notices


def test_in_place_mode_is_off_in_every_session(window, qtbot):
    window.inplace_chk.setChecked(True)
    window._save_state()
    window.settings.setValue("inplace", True)  # what v3.5.0 left behind
    again = imgconverter.MainWindow()
    qtbot.addWidget(again)
    assert not again.inplace_chk.isChecked()


@pytest.mark.parametrize("frames", ["first", "all"])
def test_files_that_finish_after_cancel_are_counted(
    window, qtbot, tmp_path, monkeypatch, frames,
):
    folder = tmp_path / "in"
    files = photos(folder, *(f"{number}.png" for number in range(12)))
    started, release = threading.Semaphore(0), threading.Event()
    real = imgconverter.convert_file

    def slow(src, *args, **kwargs):
        started.release()
        release.wait(10)
        return real(src, *args, **kwargs)

    monkeypatch.setattr(imgconverter, "convert_file", slow)
    drop(window, files)
    window.inplace_chk.setChecked(True)
    window.workers_spin.setValue(2)
    window.frames_combo.setCurrentIndex(["first", "all"].index(frames))
    window.fmt_combo.setCurrentIndex(window._fmt_values.index("webp"))
    window.convert_btn.click()
    assert started.acquire(timeout=10) and started.acquire(timeout=10)

    window.stop_btn.click()
    time.sleep(0.1)
    release.set()
    finish(window, qtbot)

    written = sorted(folder.glob("*.webp"))
    assert len(written) == 2
    assert len(list(folder.glob("*.png"))) == 10
    assert sorted(result.dst for result in window._results) == written
    assert "Stopped: 2 converted" in window.log_view.toPlainText()
    [record] = imgconverter._load_batch_history()
    assert record["counts"]["converted"] == 2

    window._notices["undo"].action_btn.click()
    finish(window, qtbot)
    assert sorted(folder.iterdir()) == sorted(files)


def test_cancel_stops_between_files_with_several_frames(qtbot, tmp_path, monkeypatch):
    folder = tmp_path / "in"
    folder.mkdir()
    files = []
    for number in range(4):
        files.append(folder / f"{number}.gif")
        frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
        frames[0].save(files[-1], save_all=True, append_images=frames[1:])
    worker = imgconverter.ConvertWorker(
        files, tmp_path / "out", imgconverter.ConvertOptions(fmt="webp"), frames="animate",
    )
    worker.file_done.connect(lambda _result: worker.stop(), Qt.ConnectionType.DirectConnection)
    with qtbot.waitSignal(worker.finished_all, timeout=10000) as finished:
        worker.start()
    worker.wait()
    assert len(finished.args[0]) == 1


def test_a_stopped_batch_is_resumed_in_the_next_session(window, qtbot, tmp_path, monkeypatch):
    files = photos(tmp_path / "in", *(f"{number}.png" for number in range(6)))
    converted = []
    real = imgconverter.convert_file

    def counted(src, *args, **kwargs):
        converted.append(src.name)
        if len(converted) == 2:
            window._worker.stop()
        return real(src, *args, **kwargs)

    monkeypatch.setattr(imgconverter, "convert_file", counted)
    drop(window, files)
    window.workers_spin.setValue(1)
    convert(window, qtbot)
    first = len(converted)
    assert first < 6

    again = imgconverter.MainWindow()
    qtbot.addWidget(again)
    notice = again._notices["resume"]
    assert notice.action_btn.text() == f"Resume {6 - first} files"
    notice.action_btn.click()
    finish(again, qtbot)

    assert sorted(converted) == sorted(path.name for path in files)
    assert len(list((tmp_path / "in" / "converted").glob("*.webp"))) == 6
    assert "resume" not in again._notices


def test_the_update_check_is_off_until_switched_on(window, qtbot, monkeypatch):
    asked = []
    monkeypatch.setattr(imgconverter, "_check_for_update", lambda version: asked.append(version) or "99.0.0")
    assert not window.update_check_chk.isChecked()
    window._maybe_check_for_update()
    assert asked == []

    window.update_check_chk.setChecked(True)
    qtbot.waitUntil(lambda: "update" in window._notices, timeout=10000)
    assert "v99.0.0" in window._notices["update"].label.text()
    assert window._update_check_enabled()


def test_a_pasted_picture_does_not_decide_the_next_session(
        window, qtbot, tmp_path, clipboard, monkeypatch):
    monkeypatch.setattr(imgconverter, "_pictures_dir", lambda: tmp_path / "Pictures")
    clipboard.mime.setImageData(QImage(40, 30, QImage.Format.Format_RGB32))
    window._paste_clipboard()
    assert window.dst_edit.text() == str(tmp_path / "Pictures")
    window._save_state()

    again = imgconverter.MainWindow()
    qtbot.addWidget(again)
    assert (again.src_edit.text(), again.dst_edit.text()) == ("", "")
    again.src_edit.setText(str(tmp_path / "two"))
    assert again.dst_edit.text() == str(tmp_path / "two" / "converted")


def in_place_batch(window, qtbot, folder, *names):
    files = photos(folder, *names)
    drop(window, files)
    window.inplace_chk.setChecked(True)
    before = pictures(folder)
    convert(window, qtbot)
    return files, before


def test_a_finished_in_place_list_stays_finished(window, qtbot, tmp_path, fake_trash):
    folder = tmp_path / "photos"
    in_place_batch(window, qtbot, folder, "a.png", "b.png")
    assert not window.convert_btn.isEnabled()
    window._dedup_worker = None
    window._on_dedup_finished([], "", False)  # what "Find similar" does at its end
    assert not window.convert_btn.isEnabled()
    after = pictures(folder)
    window._convert()
    assert not window._work_running() and pictures(folder) == after


def test_a_refused_start_keeps_the_offer_to_undo(window, qtbot, tmp_path, fake_trash):
    folder = tmp_path / "photos"
    _files, before = in_place_batch(window, qtbot, folder, "a.png")
    drop(window, photos(tmp_path / "more", "c.png"))
    window.inplace_chk.setChecked(False)
    window.dst_edit.setText(str(tmp_path / "more"))
    window._convert()  # refused: that's the source folder
    assert not window._work_running()
    window._notices["undo"].action_btn.click()
    finish(window, qtbot)
    assert pictures(folder) == before


def test_undo_can_be_tried_again(window, qtbot, tmp_path, fake_trash, monkeypatch):
    folder = tmp_path / "photos"
    _files, before = in_place_batch(window, qtbot, folder, "a.png", "b.png")
    real = imgconverter._restore_from_trash
    monkeypatch.setattr(imgconverter, "_restore_from_trash",
                        lambda trashed, original: original.name != "a.png" and real(trashed, original))
    window._notices["undo"].action_btn.click()
    finish(window, qtbot)
    assert (folder / "b.png").exists() and not (folder / "a.png").exists()
    assert not window.convert_btn.isEnabled()
    monkeypatch.setattr(imgconverter, "_restore_from_trash", real)
    window._notices["undo"].action_btn.click()
    finish(window, qtbot)
    assert pictures(folder) == before
    assert "undo" not in window._notices


def test_a_recompress_that_did_not_run_offers_no_undo(window, qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", None)
    monkeypatch.setattr(imgconverter, "JPEGTRAN_PATH", None)
    window.recompress_chk.setEnabled(True)
    window.recompress_chk.setChecked(True)
    in_place = photos(tmp_path / "photos", "a.jpg")
    drop(window, in_place)
    window.inplace_chk.setChecked(True)
    convert(window, qtbot, fmt="jpeg")
    assert "undo" not in window._notices
    assert window.convert_btn.isEnabled()


def test_the_jpeg_background_is_used(window, qtbot, tmp_path):
    src = tmp_path / "in" / "logo.png"
    src.parent.mkdir()
    Image.new("RGBA", (40, 40), (9, 9, 9, 0)).save(src)
    drop(window, [src])
    for color in ("", "#204080"):  # nothing typed means white
        window.background_edit.setText(color)
        window.dst_edit.setText(str(tmp_path / f"out{color}"))
        convert(window, qtbot, "jpeg")
        with Image.open(tmp_path / f"out{color}" / "logo.jpg") as image:
            expected = (32, 64, 128) if color else (255, 255, 255)
            assert image.getpixel((20, 20)) == pytest.approx(expected, abs=3)


def test_a_wrong_color_stops_the_batch_at_its_field(window, qtbot, tmp_path):
    drop(window, photos(tmp_path / "in", "a.png"))
    window.dst_edit.setText(str(tmp_path / "out"))
    window.fmt_combo.setCurrentIndex(window._fmt_values.index("jpeg"))
    cases = ((window.background_edit, "blurple", "white"), (window.canvas_bg_edit, "#12", "transparent"))
    window.canvas_edit.setText("80x80")
    for field, wrong, right in cases:
        window.adv_toggle.setChecked(False)
        field.setText(wrong)
        window._convert()
        assert window._worker is None
        assert field.property("validationState") == "error"
        assert window.adv_toggle.isChecked()  # the field can be seen
        field.setText(right)
        assert field.property("validationState") == ""
    # A field that has no part in this batch can't stop it.
    window.canvas_edit.setText("")
    window.background_edit.setText("blurple")
    window.canvas_bg_edit.setText("#12")
    convert(window, qtbot, "webp")
    assert window._fail_count == 0


def test_the_color_picker_fills_in_the_field(window, qtbot):
    window.background_edit.setText("#204080")
    window.background_btn.click()
    dialog = window.findChild(imgconverter.QColorDialog)
    assert dialog.currentColor().name() == "#204080"
    dialog.setCurrentColor(imgconverter.QColor("#ff8800"))
    dialog.accept()
    assert window.background_edit.text() == "#ff8800"
    picture = window.background_btn.icon().pixmap(16, 16).toImage()
    assert picture.pixelColor(8, 8).name() == "#ff8800"


def test_the_jpeg_background_shows_only_where_it_counts(window):
    window.adv_toggle.setChecked(True)
    for fmt, shown in (("auto", True), ("jpeg", True), ("png", False), ("webp", False), ("jxl", False)):
        window.fmt_combo.setCurrentIndex(window._fmt_values.index(fmt))
        for widget in (window.background_label, window.background_edit, window.background_btn):
            assert widget.isHidden() is not shown, fmt


def test_the_jpeg_background_is_remembered(window, qtbot):
    window.background_edit.setText("navy")
    window.close()
    other = imgconverter.MainWindow()
    try:
        assert other.background_edit.text() == "navy"
    finally:
        other.background_edit.setText("white")
        other.close()


def test_clearing_history_and_removing_a_profile_happen_at_once_with_undo(window, tmp_path):
    imgconverter._append_batch_history({"id": "one", "counts": {"success": 3}})
    window._refresh_history_page()
    window._clear_history_from_page()
    assert imgconverter._load_batch_history() == []
    window._notices["history"].action_btn.click()
    assert [record["id"] for record in imgconverter._load_batch_history()] == ["one"]

    profiles = [{"source": str(tmp_path / name), "output": str(tmp_path / "out")} for name in ("a", "b")]
    imgconverter._save_watch_profiles(profiles)
    window._refresh_watch_page()
    window.watch_page_table.selectRow(0)
    window._remove_watch_profile_from_page()
    assert [p["source"] for p in imgconverter._load_watch_profiles()] == [str(tmp_path / "b")]
    window._notices["watch"].action_btn.click()
    assert [p["source"] for p in imgconverter._load_watch_profiles()] == [str(tmp_path / n) for n in "ab"]


def test_every_control_has_a_name_and_high_contrast_uses_system_colors(window, monkeypatch):
    from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel, QWidget

    unnamed = []
    for widget in window.findChildren(QWidget):
        kind = widget.metaObject().className()
        if widget.focusPolicy() == Qt.FocusPolicy.NoFocus or isinstance(widget, QLabel):
            continue
        if kind in ("QComboBoxListView", "QScrollBar", "QSplitterHandle", "QHeaderView", "QTabBar") \
                or widget.objectName().startswith("qt_"):
            continue  # parts of a named control
        if widget.accessibleName() or isinstance(widget, QAbstractButton) and widget.text().strip():
            continue
        unnamed.append(f"{kind} {widget.objectName()}")
    assert unnamed == []

    app = QApplication.instance()
    monkeypatch.setattr(imgconverter, "_high_contrast", lambda _app: True)
    imgconverter._apply_app_theme(app)
    assert app.styleSheet() == ""
    window_color = app.palette().color(app.palette().ColorRole.Window).name()
    assert window_color == app.style().standardPalette().color(app.palette().ColorRole.Window).name()
    assert window_color != imgconverter.CAT["base"]
    monkeypatch.setattr(imgconverter, "_high_contrast", lambda _app: False)
    imgconverter._apply_app_theme(app)
    assert app.palette().color(app.palette().ColorRole.Window).name() == imgconverter.CAT["base"]
    assert app.styleSheet()
    app.setStyleSheet("")


def test_the_theme_follows_contrast_changes_only_where_qt_signals_them(monkeypatch):
    applied = []
    monkeypatch.setattr(imgconverter, "_apply_app_theme", applied.append)

    class Signal:
        def __init__(self):
            self.slots = []

        def connect(self, slot):
            self.slots.append(slot)

    def app_with(**hints):
        accessibility = type("AccessibilityHints", (), hints)()
        style_hints = type("StyleHints", (), {"accessibility": lambda self: accessibility})()
        return type("App", (), {"styleHints": lambda self: style_hints})()

    # PyQt 6.11 exposes the change as a plain method, and older Qt has no accessibility hints.
    assert imgconverter._follow_contrast_preference(app_with(contrastPreferenceChanged=lambda self: None)) is False
    no_hints = type("App", (), {"styleHints": lambda self: object()})()
    assert imgconverter._follow_contrast_preference(no_hints) is False
    signal = Signal()
    app = app_with(contrastPreferenceChanged=signal)
    assert imgconverter._follow_contrast_preference(app) is True
    signal.slots[0](1)
    assert applied == [app]


def test_the_convert_page_fits_at_the_default_and_minimum_sizes(window, qtbot):
    from PyQt6.QtWidgets import QApplication

    window.show()
    for size in ((1240, 820), (760, 560), (1600, 900)):
        window.resize(*size)
        for _ in range(4):
            QApplication.processEvents()
        bar = window._convert_viewport.parent().horizontalScrollBar()
        assert bar.maximum() == 0, size
    assert window.recipe_splitter.orientation() == Qt.Orientation.Horizontal


def settle(window, rounds=6):
    from PyQt6.QtWidgets import QApplication

    for _ in range(rounds):
        QApplication.processEvents()


def test_the_batch_summary_tiles_keep_their_labels_with_a_taller_font(window, qtbot, tmp_path):
    # DejaVu Sans on Linux is taller than Segoe UI, and so is a bigger system font.
    window.show()
    window.resize(1280, 800)
    drop(window, photos(tmp_path / "in", "a.jpg"))
    qtbot.waitUntil(lambda: window._scan_result is not None, timeout=30000)
    window.summary_panel.setStyleSheet(
        "QLabel#statValue { font-size: 24px; } QLabel#statLabel { font-size: 14px; }"
    )
    settle(window)

    panel = window.summary_panel
    assert panel.height() >= panel.minimumSizeHint().height()
    assert window.log_container.height() == panel.height()
    cards = panel.findChildren(imgconverter.QFrame, "statCard")
    assert cards
    for card in cards:
        label = next(w for w in card.findChildren(imgconverter.QLabel) if w.objectName() == "statLabel")
        assert card._val.geometry().bottom() < label.geometry().top(), card._stat_label
        assert label.height() >= label.sizeHint().height(), card._stat_label


def test_the_sidebar_shows_the_whole_app_name_in_a_wider_font(window):
    from PyQt6.QtCore import QPoint

    def name_fits():
        rail = window.nav_rail
        right = title.mapTo(rail, QPoint(title.width(), 0)).x()
        return title.width() >= title.minimumSizeHint().width() and right <= rail.width()

    window.show()
    window.resize(1280, 800)
    title = window.nav_brand_title
    title.setStyleSheet("font-size: 48px; font-weight: 800;")
    settle(window)
    assert name_fits()

    window.resize(820, 700)
    settle(window)
    assert window.nav_rail.width() == 72
    window.resize(1280, 800)
    settle(window)
    assert name_fits()


def test_htj2k_is_offered_only_when_imagecodecs_can_write_it(window, monkeypatch):
    if imgconverter._htj2k_codec() is None:
        pytest.skip("imagecodecs isn't installed")
    window.fmt_combo.setCurrentIndex(window._fmt_values.index("htj2k"))
    assert window.quality_slider.isVisibleTo(window)
    assert window._review_output_label() == ("htj2k", "HTJ2K")

    monkeypatch.setattr(imgconverter, "_htj2k_codec", lambda: None)
    plain = imgconverter.MainWindow()
    try:
        assert "htj2k" not in plain._fmt_values
    finally:
        plain.close()
