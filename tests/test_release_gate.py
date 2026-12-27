"""Unit coverage for the isolated release-gate evidence helpers."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


def _release_gate_module():
    path = Path(__file__).resolve().parents[1] / "packaging" / "release_gate.py"
    spec = importlib.util.spec_from_file_location("imgconverter_release_gate", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_release_gate_reads_source_version_and_builds_pypi_sbom():
    gate = _release_gate_module()
    repo_root = Path(__file__).resolve().parents[1]
    version = gate._read_app_version(repo_root)
    sbom = gate._build_sbom([
        {"name": "PyQt6-Qt6", "version": "6.10.0"},
        {"name": "Pillow", "version": "12.3.0"},
    ])

    assert version == "3.9.3"
    assert sbom["schema_version"] == gate.GATE_SCHEMA_VERSION
    assert sbom["components"][0]["purl"] == "pkg:pypi/pillow/12.3.0"
    assert sbom["components"][1]["purl"] == "pkg:pypi/pyqt6-qt6/6.10.0"


def test_release_gate_smoke_environment_isolated_and_headless(tmp_path, monkeypatch):
    gate = _release_gate_module()
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
    environment = gate._smoke_environment(tmp_path / "home")

    assert environment["HOME"] == str(tmp_path / "home")
    assert environment["USERPROFILE"] == str(tmp_path / "home")
    assert environment["PIP_CACHE_DIR"] == str(tmp_path / "home" / "pip-cache")
    assert environment["QT_QPA_PLATFORM"] == "offscreen"


def test_release_gate_cleans_only_generated_outputs_and_redacts_temp_paths(tmp_path):
    gate = _release_gate_module()
    output_dir = tmp_path / "release"
    output_dir.mkdir()
    (output_dir / "ImgConverter.exe").write_bytes(b"old")
    (output_dir / "ImgConverter-Setup-3.9.2.exe").write_bytes(b"old")
    (output_dir / "logs").mkdir()
    (output_dir / "logs" / "old.log").write_text("old", encoding="utf-8")
    keep = output_dir / "operator-note.txt"
    keep.write_text("keep", encoding="utf-8")

    gate._reset_output_dir(output_dir)

    assert not (output_dir / "ImgConverter.exe").exists()
    assert not (output_dir / "ImgConverter-Setup-3.9.2.exe").exists()
    assert not (output_dir / "logs").exists()
    assert keep.read_text(encoding="utf-8") == "keep"
    assert gate._redact_temporary({"path": str(tmp_path)}, tmp_path) == {
        "path": "<temporary>"
    }


def test_release_gate_needs_exiftool(tmp_path, monkeypatch):
    gate = _release_gate_module()
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)
    args = SimpleNamespace(repo_root=tmp_path, output_dir=tmp_path / "release", timeout=60)
    with pytest.raises(gate.GateError, match="ExifTool"):
        gate._run_gate(args)
    assert not (tmp_path / "release").exists()


def test_the_claimed_python_versions_are_the_tested_range():
    """Classifiers start at requires-python, and the gate wants both ends tested."""
    import tomllib

    gate = _release_gate_module()
    repo_root = Path(__file__).resolve().parents[1]
    claimed = gate._claimed_versions(repo_root)
    project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert claimed[0] == project["requires-python"].removeprefix(">=")
    assert claimed == sorted(claimed, key=lambda v: tuple(map(int, v.split("."))))
    jxl = [dep for dep in project["optional-dependencies"]["all"] if dep.startswith("pillow-jxl-plugin")]
    assert jxl and "python_version < '3.15'" in jxl[0]  # no cp315 wheel, so .[all] skips it there

    assert gate._untested_ends(claimed, {"3.12"}) == [claimed[0], claimed[-1]]
    assert gate._untested_ends(claimed, {claimed[0], claimed[-1]}) == []


def test_the_gate_takes_more_interpreters_to_test_with():
    gate = _release_gate_module()
    seen = {}
    gate._run_gate = lambda args: seen.setdefault("args", args) and Path(".")
    gate.main(["--test-python", "py311.exe", "--test-python", "py314.exe"])
    assert seen["args"].test_python == [Path("py311.exe"), Path("py314.exe")]


def test_the_exe_is_not_built_on_python_315_with_pyinstaller_6_22_3():
    gate = _release_gate_module()
    gate._check_exe_python((3, 14), [{"name": "pyinstaller", "version": "6.22.3"}])
    gate._check_exe_python((3, 15), [{"name": "pyinstaller", "version": "6.23.0"}])
    with pytest.raises(gate.GateError, match="python3t.dll"):
        gate._check_exe_python((3, 15), [{"name": "pyinstaller", "version": "6.22.3"}])


def test_the_gate_refuses_an_exe_with_qt_software_opengl():
    """The app draws with widgets only; the 20 MB fallback renderer is dead weight."""
    gate = _release_gate_module()
    gate._check_bundle(["PyQt6\\Qt6\\bin\\Qt6Gui.dll", "base_library.zip"])
    with pytest.raises(gate.GateError, match="opengl32sw.dll"):
        gate._check_bundle(["PyQt6\\Qt6\\bin\\opengl32sw.dll", "PyQt6\\Qt6\\bin\\Qt6Gui.dll"])


def test_the_spec_leaves_software_opengl_out():
    spec = (Path(__file__).resolve().parents[1] / "ImgConverter.spec").read_text(encoding="utf-8")
    assert "opengl32sw.dll" in spec and "a.binaries = [" in spec
