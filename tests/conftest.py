"""Shared pytest fixtures for ImgConverter regression tests."""
import sys
import tempfile
import threading
from pathlib import Path

import pytest

# Make `imgconverter` importable when running `pytest` from repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture
def tmp_workdir():
    """Provide an isolated working directory per test."""
    with tempfile.TemporaryDirectory(prefix="imgconverter-test-") as td:
        yield Path(td)
        _close_open_journals()


def _close_open_journals():
    """A batch closes its journal when it ends. Tests that start one by hand don't."""
    import imgconverter

    while imgconverter._OPEN_JOURNALS:
        imgconverter._OPEN_JOURNALS.popitem()[1].close()


@pytest.fixture
def rgb_image():
    """Synthetic RGB PIL image with a few non-trivial pixel patches."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (200, 150), (40, 40, 60))
    d = ImageDraw.Draw(img)
    d.rectangle([10, 10, 60, 60], fill=(220, 50, 100))
    d.rectangle([70, 30, 130, 90], fill=(50, 220, 100))
    d.rectangle([140, 60, 190, 130], fill=(50, 100, 220))
    return img


@pytest.fixture
def rgba_image():
    """Synthetic RGBA PIL image with real transparency."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([10, 10, 90, 90], fill=(200, 100, 50, 200))
    return img


@pytest.fixture(autouse=True)
def isolated_batch_history(monkeypatch, tmp_path):
    """Keep persistent GUI/test state away from the real user profile."""
    import imgconverter

    monkeypatch.setattr(imgconverter, "BATCH_HISTORY_PATH", tmp_path / "batch-history.json")
    monkeypatch.setattr(imgconverter, "WATCH_STATE_PATH", tmp_path / "watch-state.sqlite")
    monkeypatch.setattr(imgconverter, "WATCH_PROFILES_FILE", tmp_path / "watch-profiles.json")
    monkeypatch.setattr(imgconverter, "BATCH_JOURNAL_PATH", tmp_path / "batch-journal.json")
    monkeypatch.setattr(imgconverter, "USER_LOG_PATH", tmp_path / "log" / "imgconverter.log")
    (tmp_path / "log").mkdir()
    # main() puts its crash handler here, which would hide later errors from pytest.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    def isolated_settings():
        settings_class = imgconverter.QSettings
        if hasattr(settings_class, "Format"):
            return settings_class(
                str(tmp_path / "settings.ini"),
                settings_class.Format.IniFormat,
            )
        # Preserve tests that replace QSettings with a small constructor spy.
        return settings_class("ImgConverter", "ImgConverter")

    monkeypatch.setattr(imgconverter, "_app_settings", isolated_settings)
    # Shell integration tests fake the registry; the Windows 11 menu would install a real package.
    monkeypatch.setattr(imgconverter, "_windows_build", lambda: 0)
    yield
    _close_open_journals()


def fake_trash_in(folder: Path):
    """Return a stand-in for the Recycle Bin that keeps files in ``folder``."""
    import itertools
    import os

    numbers = itertools.count(1)
    folder.mkdir(parents=True, exist_ok=True)

    def move(path):
        path = Path(path)
        while True:
            target = folder / f"{os.getpid()}-{next(numbers)}-{path.name}"
            if not target.exists():
                break
        try:
            path.rename(target)
        except OSError:
            return False, None
        return True, target

    return move


@pytest.fixture(autouse=True)
def fake_trash(monkeypatch, tmp_path):
    """Send in-place originals to a test folder, never the user's Recycle Bin."""
    import imgconverter

    folder = tmp_path / "fake-trash"
    monkeypatch.setattr(imgconverter, "_move_to_trash", fake_trash_in(folder))
    return folder
