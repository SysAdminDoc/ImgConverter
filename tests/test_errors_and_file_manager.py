"""Unexpected errors leave a log, and the file manager menu starts the right program."""
import ctypes
import os
import shlex
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import imgconverter


def _split(command: str) -> list[str]:
    """Split a command the way the system does before it starts a program."""
    if sys.platform != "win32":
        return shlex.split(command)
    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    count = ctypes.c_int()
    return list(parse(command, ctypes.byref(count))[:count.value])


@pytest.fixture
def boxes(monkeypatch):
    shown = []
    monkeypatch.setattr(imgconverter, "_show_error_box", shown.append)
    return shown


@pytest.fixture
def crash_logs(monkeypatch, tmp_path):
    monkeypatch.setattr(imgconverter, "USER_LOG_PATH", tmp_path / "state" / "imgconverter.log")
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    return lambda: sorted((tmp_path / "state" / "crashes").glob("crash-*.txt"))


def _fail(error: Exception) -> None:
    """Send an error the way Python does when nothing caught it."""
    try:
        raise error
    except Exception:
        sys.excepthook(*sys.exc_info())


# File manager menu


@pytest.mark.parametrize("system", ["Windows", "Linux", "Darwin"])
def test_the_packaged_app_starts_itself(system, monkeypatch, tmp_path):
    app = tmp_path / "My Apps" / "ImgConverter.exe"
    monkeypatch.setattr(imgconverter.platform, "system", lambda: system)
    monkeypatch.setattr(sys, "executable", str(app))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    for command in imgconverter._shell_commands("Web Optimized"):
        assert "imgconverter.py" not in command
        assert "Web Optimized" in command
        assert command.startswith(("'", '"')) or " " not in str(app)


MENU_DLL = Path(__file__).resolve().parents[1] / "packaging" / "shellmenu" / "out" / "ImgConverterMenu.dll"


@pytest.mark.skipif(sys.platform != "win32" or not MENU_DLL.is_file(),
                    reason="needs the Windows 11 menu DLL from packaging/shellmenu/build_shellmenu.py")
def test_the_windows11_menu_runs_the_registered_commands(tmp_path):
    import json
    import shutil

    menu = tmp_path / "menu"
    menu.mkdir()
    shutil.copy2(MENU_DLL, menu / MENU_DLL.name)
    record, recorder = tmp_path / "runs.jsonl", tmp_path / "record.py"
    recorder.write_text("import json, sys\nwith open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                        "    f.write(json.dumps(sys.argv[2:]) + chr(10))\n", encoding="utf-8")
    base = f'"{sys.executable}" "{recorder}" "{record}"'
    (menu / "shellmenu.cfg").write_text(f"Files={base} --files\nFolder={base} --input\n", encoding="utf-8")
    photo, folder = tmp_path / "red barn.jpg", tmp_path / "trip photos"
    photo.write_bytes(b"x")
    folder.mkdir()

    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16),
                    ("d4", ctypes.c_ubyte * 8)]

    ole32, shell32 = ctypes.OleDLL("ole32"), ctypes.OleDLL("shell32")

    def guid(text):
        value = GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p("{" + text + "}"), ctypes.byref(value))
        return value

    def method(obj, index, *argtypes, restype=ctypes.HRESULT):
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])

    ctypes.windll.ole32.CoInitializeEx(None, 2)
    dll = ctypes.OleDLL(str(menu / MENU_DLL.name))
    factory, command, items = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    dll.DllGetClassObject(ctypes.byref(guid("7A3E5C1D-2B4F-4E8A-9C61-3F0D2B7E9A15")),
                          ctypes.byref(guid("00000001-0000-0000-C000-000000000046")), ctypes.byref(factory))
    method(factory, 3, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
        factory, None, ctypes.byref(guid("A08CE4D0-FA25-44AB-B57C-C7B1C323E0B9")), ctypes.byref(command))
    make_pidl = ctypes.windll.shell32.ILCreateFromPathW
    make_pidl.restype, make_pidl.argtypes = ctypes.c_void_p, [ctypes.c_wchar_p]
    pidls = (ctypes.c_void_p * 2)(make_pidl(str(photo)), make_pidl(str(folder)))
    shell32.SHCreateShellItemArrayFromIDLists(2, pidls, ctypes.byref(items))

    title = ctypes.c_void_p()
    method(command, 3, ctypes.c_void_p, ctypes.c_void_p)(command, None, ctypes.byref(title))
    assert ctypes.wstring_at(title.value) == "Convert with ImgConverter"
    ole32.CoTaskMemFree(title)
    method(command, 8, ctypes.c_void_p, ctypes.c_void_p)(command, items, None)  # Invoke
    for obj in (items, command):
        method(obj, 2, restype=ctypes.c_ulong)(obj)
    for pidl in pidls:
        ole32.CoTaskMemFree(ctypes.c_void_p(pidl))

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (
            not record.exists() or len(record.read_text(encoding="utf-8").splitlines()) < 2):
        time.sleep(0.2)
    runs = sorted(json.loads(line) for line in record.read_text(encoding="utf-8").splitlines())
    assert runs == [["--files", str(photo)], ["--input", str(folder)]]
    assert dll.DllCanUnloadNow() == 0  # S_OK once everything is released


@pytest.mark.skipif(sys.platform != "win32", reason="checks how Windows splits a command")
@pytest.mark.parametrize("frozen", [True, False])
def test_the_command_line_accepts_what_explorer_runs(frozen, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "My Apps" / "ImgConverter.exe"))
    photo = str(tmp_path / "red barn.heic")
    files, folders = (_split(command.replace("%1", photo))
                      for command in imgconverter._shell_commands("Web Optimized"))
    skip = 1 if frozen else 2  # Python also gets the script
    args = imgconverter._build_parser().parse_args(files[skip:])
    assert (args.files, args.preset, args.show_errors) == ([photo], "Web Optimized", True)
    args = imgconverter._build_parser().parse_args(folders[skip:])
    assert (args.input, args.preset, args.show_errors) == (photo, "Web Optimized", True)


def _run(monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["imgconverter", "--no-exiftool", "--workers", "1", *args])
    with pytest.raises(SystemExit) as stop:
        imgconverter.main()
    return stop.value.code


def test_a_failed_conversion_from_the_file_manager_shows_why(boxes, crash_logs, monkeypatch, tmp_path):
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"\x89PNG\r\n\x1a\nnot a picture")
    monkeypatch.setattr(sys, "stdout", None)  # what a packaged app gets from Explorer
    monkeypatch.setattr(sys, "stderr", None)
    assert _run(monkeypatch, "--show-errors", "--files", str(broken)) == imgconverter.EXIT_TOTAL_FAILURE
    assert len(boxes) == 1 and "broken.png" in boxes[0] and "[FAIL]" in boxes[0]


def test_no_message_when_everything_worked(boxes, crash_logs, monkeypatch, tmp_path, capsys):
    photo = tmp_path / "photo.png"
    Image.new("RGB", (8, 8), "red").save(photo)
    assert _run(monkeypatch, "--show-errors", "--files", str(photo)) == imgconverter.EXIT_OK
    assert boxes == [] and "Done: 1 converted" in capsys.readouterr().out
    assert (tmp_path / "converted" / "photo.jpg").is_file()


def test_no_message_box_without_the_flag(boxes, crash_logs, monkeypatch, tmp_path):
    assert _run(monkeypatch, "--files", str(tmp_path / "gone.png")) != imgconverter.EXIT_OK
    assert boxes == []


# Crash logs


def test_an_unexpected_error_is_logged_without_folder_names(crash_logs, capsys):
    shown = []
    imgconverter._install_crash_handler(lambda error, path: shown.append((error, path)))
    home = Path.home()
    _fail(FileNotFoundError(2, "No such file", r"D:\Family\Jane Doe\passport.jpg"))
    _fail(PermissionError(13, "Denied", str(home / "Private" / "a.jpg")))
    _fail(RuntimeError("bad file /mnt/family/jane/b.jpg here"))
    logs = crash_logs()
    assert [path for _error, path in shown] == logs and len(logs) == 3
    text = "".join(path.read_text(encoding="utf-8") for path in logs)
    assert "passport.jpg" in text and "b.jpg here" in text
    for private in ("Family", "Jane", "Private", str(home), str(home).replace("\\", "\\\\"), "/mnt"):
        assert private not in text.replace("test_an_unexpected", ""), private
    assert imgconverter.APP_VERSION in text and "in _fail" in text
    assert "Jane" not in shown[0][0]


@pytest.mark.parametrize("message", [
    r"""[WinError 3] can't find: "D:\\Bob's Photos\\Secret Trip\\x.jpg" """,
    r"cannot read 'D:\Bob's Photos\Secret Trip\x.jpg'",
    r"cannot read D:\Bob's Photos\Secret Trip\x.jpg",
    r"no access: 'D:\Bob Smith\Secret Trip'",
    r"no access to \\nas\Bob\Secret Trip: denied",
    r"moved 'D:\Bob\Secret\x.jpg' -> 'E:\Bob Smith\Secret Trip'",
])
def test_folder_names_never_reach_a_crash_log(message):
    text = imgconverter._redact_traceback(message)
    assert not any(private in text for private in ("Bob", "Photos", "Secret", "Trip", "Smith", "nas")), text
    assert ("x.jpg" in message) == ("x.jpg" in text), text


@pytest.mark.parametrize("line", [
    r"[ERROR] couldn't move D:\Photos\Jane Doe\x.jpg: access denied",
    "[ERROR] couldn't open Photos/Jane Doe/x.jpg",
    r"[ERROR] couldn't open D:Photos\Jane\x.jpg",
])
def test_folder_names_never_reach_the_support_bundle(tmp_path, monkeypatch, line):
    log = tmp_path / "imgconverter.log"
    log.write_text(line + "\n[INFO] 3 converted (1.5 files/sec), see https://example.org/a/b\n", encoding="utf-8")
    monkeypatch.setattr(imgconverter, "USER_LOG_PATH", log)
    bundle = imgconverter.export_support_bundle(tmp_path / "support.zip", recent_log=line)
    with zipfile.ZipFile(bundle) as archive:
        disk, window = (archive.read(name).decode("utf-8") for name in ("recent-log.txt", "gui-log.txt"))
    for text in (disk, window):
        assert "x.jpg" in text
        assert not any(private in text for private in ("Photos", "Jane", "Doe")), text
    assert "(1.5 files/sec), see https://example.org/a/b" in disk


@pytest.mark.parametrize("piece", ["'/", "\"/'", "'C:\\", "a/", "a b/c d.jpg "])
def test_cleaning_a_long_text_takes_time_in_step_with_its_length(piece):
    def took(length):
        text = piece * (length // len(piece))
        start = time.perf_counter()
        imgconverter._redact_traceback(text)
        return time.perf_counter() - start

    short = min(took(15_000) for _ in range(3))
    long = min(took(60_000) for _ in range(3))
    assert long < 0.5 and long < 10 * short + 0.05, (short, long)


def test_a_percent_sign_in_a_preset_name(monkeypatch):
    """Windows and Linux file managers read %1 and %F, and turn %% back into %."""
    for system, selection in (("Windows", '"%1"'), ("Linux", "%F")):
        monkeypatch.setattr(imgconverter.platform, "system", lambda: system)
        command = imgconverter._shell_commands("50% size")[0]
        assert "50%% size" in command and command.endswith(f" {selection}")


def test_a_repeated_error_is_logged_once_and_old_logs_go(crash_logs, capsys):
    shown = []
    imgconverter._install_crash_handler(lambda error, path: shown.append(path))
    for _ in range(3):
        _fail(ValueError("same place"))
    assert len(crash_logs()) == len(shown) == 1
    for number in range(imgconverter.CRASH_LOGS_KEPT + 4):
        newest = imgconverter._save_crash_log(f"error {number}")
    kept = crash_logs()
    assert len(kept) == imgconverter.CRASH_LOGS_KEPT and kept[-1] == newest


def test_crashes_at_the_same_moment_keep_their_own_logs(crash_logs, monkeypatch):
    import datetime

    class StoppedClock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 24, 1, 50, 0, 123456)

    monkeypatch.setattr(datetime, "datetime", StoppedClock)
    written = [imgconverter._save_crash_log(f"error {number}") for number in range(10)]
    assert len(set(written)) == len(crash_logs()) == 10
    assert crash_logs()[-1] == written[-1]


def test_an_error_in_a_thread_is_logged_too(crash_logs, capsys):
    shown = []
    imgconverter._install_crash_handler(lambda error, path: shown.append(error))
    for target in (lambda: 1 / 0, sys.exit):
        thread = threading.Thread(target=target)
        thread.start()
        thread.join()
    assert shown == ["ZeroDivisionError: division by zero"] and len(crash_logs()) == 1


def test_a_crash_inside_a_codec_is_kept_for_the_next_start(crash_logs, monkeypatch):
    import faulthandler
    monkeypatch.setattr(faulthandler, "enable", lambda file: None)
    folder = imgconverter._crash_dir()
    folder.mkdir(parents=True)
    (folder / "native-1.txt").write_text("Fatal Python error: Segmentation fault", encoding="utf-8")
    (folder / "native-2.txt").touch()
    imgconverter._log_native_crashes()
    try:
        assert [path.name for path in folder.glob("native-*.txt")] == [f"native-{os.getpid()}.txt"]
        assert len(crash_logs()) == 1
        assert "Segmentation fault" in crash_logs()[0].read_text(encoding="utf-8")
    finally:
        imgconverter._native_crash_file.close()


def test_the_support_bundle_has_the_crash_logs(crash_logs, tmp_path, capsys):
    imgconverter._install_crash_handler(lambda error, path: None)
    _fail(ValueError("for the bundle"))
    bundle = imgconverter.export_support_bundle(tmp_path / "support.zip")
    with zipfile.ZipFile(bundle) as archive:
        name = f"crashes/{crash_logs()[0].name}"
        assert "for the bundle" in archive.read(name).decode("utf-8")


def test_an_error_behind_a_button_shows_a_notice_and_the_app_goes_on(crash_logs, capsys):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    window = imgconverter.MainWindow()
    try:
        imgconverter._install_crash_handler(
            lambda error, path: window.unexpected_error.emit(error, str(path)))
        window.scan_btn.clicked.disconnect()
        window.scan_btn.clicked.connect(lambda _checked=False: 1 / 0)
        window.scan_btn.click()
        app.processEvents()
        notice = window._notices["crash"]
        assert str(crash_logs()[0]) in notice.label.text()
        assert not notice.action_btn.isHidden()
        assert "ZeroDivisionError" in window.log_view.toPlainText()
    finally:
        window.close()
        window.deleteLater()


def test_an_error_before_the_window_opens_shows_a_message(boxes, crash_logs, monkeypatch, capsys):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(imgconverter, "QApplication", lambda _argv: app)
    monkeypatch.setattr(imgconverter, "_log_native_crashes", lambda: None)
    monkeypatch.setattr(imgconverter, "MainWindow", lambda: 1 / 0)
    monkeypatch.setattr(sys, "argv", ["imgconverter"])
    try:
        imgconverter.main()
    except ZeroDivisionError:
        sys.excepthook(*sys.exc_info())
    assert len(boxes) == 1
    assert "ZeroDivisionError" in boxes[0] and str(crash_logs()[0]) in boxes[0]
