"""Build and verify an unsigned, reproducible local release candidate.

The gate intentionally owns its temporary virtual environment and PyInstaller
work directories.  It leaves only machine-readable release evidence under the
requested output directory and never invokes a signing tool.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


GATE_SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SECONDS = 1800
_VERSION_RE = re.compile(r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_GENERATED_OUTPUTS = {
    "ImgConverter.exe", "ImgConverter", "ImgConverter.exe.sha256",
    "ImgConverter.sha256", "dependencies.txt", "sbom.json",
    "provenance.json", "release-manifest.json", "SHA256SUMS",
}


class GateError(RuntimeError):
    """A release-gate step failed or produced an incomplete artifact."""


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _read_app_version(repo_root: Path) -> str:
    source = (repo_root / "imgconverter.py").read_text(encoding="utf-8")
    match = _VERSION_RE.search(source)
    if not match:
        raise GateError("could not read APP_VERSION from imgconverter.py")
    return match.group(1)


def _run(
    command: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        log_path.write_text(
            f"TIMEOUT after {timeout}s\n\n{stdout}\n{stderr}",
            encoding="utf-8",
        )
        raise GateError(
            f"command timed out after {timeout}s; see {log_path}"
        ) from exc
    log_path.write_text(
        f"$ {command if isinstance(command, str) else ' '.join(command)}\n\n"
        + completed.stdout + completed.stderr,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise GateError(
            f"command exited {completed.returncode}; see {log_path}"
        )
    return completed


def _claimed_versions(repo_root: Path) -> list[str]:
    """The Python versions pyproject.toml's classifiers claim, oldest first."""
    text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    found = set(re.findall(r'"Programming Language :: Python :: (3\.\d+)"', text))
    return sorted(found, key=lambda version: tuple(map(int, version.split("."))))


def _untested_ends(claimed: list[str], tested: set[str]) -> list[str]:
    """The oldest and newest claimed versions the suite hasn't run on."""
    ends = dict.fromkeys(claimed[:1] + claimed[-1:])
    return [version for version in ends if version not in tested]


def _floor_pins(repo_root: Path, version: tuple[int, int]) -> tuple[str, ...]:
    """DEP_FLOORS from imgconverter.py as exact pins, without what this Python can't install."""
    found = {}
    for node in ast.parse((repo_root / "imgconverter.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = node.value
    floors = ast.literal_eval(found["DEP_FLOORS"])
    newer = ast.literal_eval(found["DEP_MIN_PYTHON"])
    return tuple(f"{name}=={floor}" for module, (name, floor) in floors.items()
                 if version >= newer.get(module, version))


def _suite(interpreter: Path, venv_dir: Path, *, repo_root: Path, env: dict[str, str],
           logs: Path, basetemp: Path, timeout: int, floors: tuple[str, ...] = ()) -> str:
    """Install .[all,dev] for one more Python and run the suite. Returns its X.Y version.

    ``floors`` pins packages to their declared minimums.
    """
    _run([str(interpreter), "-m", "venv", str(venv_dir)],
         cwd=repo_root, env=env, log_path=logs / f"venv-{venv_dir.name}.log", timeout=timeout)
    python = _venv_python(venv_dir)
    version = _run([str(python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                   cwd=repo_root, env=env, log_path=logs / f"version-{venv_dir.name}.log",
                   timeout=timeout).stdout.strip()
    label = f"{version}-floors" if floors else version
    _run([str(python), "-m", "pip", "install", "--disable-pip-version-check", ".[all,dev]", *floors],
         cwd=repo_root, env=env, log_path=logs / f"pip-all-dev-{label}.log", timeout=timeout)
    _run([str(python), "-m", "pytest", "-q", "--basetemp", str(basetemp)],
         cwd=repo_root, env=env, log_path=logs / f"pytest-{label}.log", timeout=timeout)
    return version


# PyInstaller up to this release leaves python3t.dll out of an exe built on Python 3.15,
# and 3.15's abi3.abi3t extensions need it (pyinstaller#9562, fixed after 6.22.3).
PYTHON3T_MISSING_UP_TO = (6, 22, 3)


def _check_exe_python(version: tuple[int, int], packages: list[dict[str, str]]) -> None:
    """Refuse to build the exe on Python 3.15 or newer with a PyInstaller that breaks it."""
    found = next((p["version"] for p in packages if p["name"].lower() == "pyinstaller"), "0")
    if version >= (3, 15) and tuple(map(int, re.findall(r"\d+", found)[:3])) <= PYTHON3T_MISSING_UP_TO:
        raise GateError(
            f"PyInstaller {found} leaves python3t.dll out of an exe built on Python 3.15, so "
            "its abi3t extensions don't load. Run the gate from Python 3.14 and pass 3.15 "
            "with --test-python.")


# Files the packaged app must not carry.
UNWANTED_IN_BUNDLE = {
    "opengl32sw.dll": "Qt's software OpenGL renderer; the app never uses OpenGL",
}


def _bundled_names(python: Path, artifact: Path, *, repo_root: Path, env: dict[str, str],
                   logs: Path, timeout: int) -> list[str]:
    """The names inside a one-file PyInstaller exe, read from its table of contents."""
    script = ("import sys\nfrom PyInstaller.archive.readers import CArchiveReader\n"
              "print('\\n'.join(CArchiveReader(sys.argv[1]).toc))")
    listed = _run([str(python), "-c", script, str(artifact)], cwd=repo_root, env=env,
                  log_path=logs / "bundle-contents.log", timeout=timeout)
    return [line.strip() for line in listed.stdout.splitlines() if line.strip()]


def _check_bundle(names: list[str]) -> None:
    for name in names:
        reason = UNWANTED_IN_BUNDLE.get(re.split(r"[\\/]", name)[-1].lower())
        if reason:
            raise GateError(f"the exe contains {name} ({reason})")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _reset_output_dir(output_dir: Path) -> None:
    """Remove only files generated by this gate from its dedicated output dir."""
    for name in _GENERATED_OUTPUTS:
        path = output_dir / name
        if path.is_file() or path.is_symlink():
            path.unlink()
    for path in output_dir.glob("ImgConverter-Setup-*.exe"):
        path.unlink()
    logs = output_dir / "logs"
    if logs.is_dir():
        shutil.rmtree(logs)


def _redact_temporary(value: object, temporary_root: Path) -> object:
    if isinstance(value, str):
        return value.replace(str(temporary_root), "<temporary>")
    if isinstance(value, list):
        return [_redact_temporary(item, temporary_root) for item in value]
    if isinstance(value, dict):
        return {
            key: _redact_temporary(item, temporary_root)
            for key, item in value.items()
        }
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_value(repo_root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode:
        return None
    return completed.stdout.strip() or None


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _pip_list(
    python: Path, *, repo_root: Path, env: dict[str, str], logs: Path, timeout: int,
) -> list[dict[str, str]]:
    completed = _run(
        [str(python), "-m", "pip", "list", "--format=json"],
        cwd=repo_root,
        env=env,
        log_path=logs / "pip-list.log",
        timeout=timeout,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise GateError("pip list did not return JSON") from exc
    if not isinstance(payload, list):
        raise GateError("pip list returned a non-list payload")
    return [
        {"name": str(item["name"]), "version": str(item["version"])}
        for item in payload
        if isinstance(item, dict) and "name" in item and "version" in item
    ]


def _build_sbom(packages: list[dict[str, str]]) -> dict:
    components = []
    for package in sorted(packages, key=lambda item: item["name"].casefold()):
        normalized = re.sub(r"[-_.]+", "-", package["name"]).lower()
        components.append({
            "name": package["name"],
            "version": package["version"],
            "purl": f"pkg:pypi/{normalized}/{package['version']}",
        })
    return {
        "schema_version": GATE_SCHEMA_VERSION,
        "bom_format": "imgconverter-local-sbom",
        "components": components,
    }


def _smoke_environment(smoke_home: Path) -> dict[str, str]:
    environment = os.environ.copy()
    # Keep packaged CLI history, journal, presets, and Qt state out of the
    # operator's profile while retaining an entirely headless execution path.
    environment["HOME"] = str(smoke_home)
    environment["USERPROFILE"] = str(smoke_home)
    environment["PIP_CACHE_DIR"] = str(smoke_home / "pip-cache")
    environment["QT_QPA_PLATFORM"] = "offscreen"
    environment["PYTHONUTF8"] = "1"
    environment["IMGCONVERTER_SETTINGS"] = str(smoke_home / "settings.ini")
    environment["TEMP"] = environment["TMP"] = environment["TMPDIR"] = str(smoke_home)
    return environment


def _check_window(command: list[str], *, home: Path, env: dict[str, str], logs: Path,
                  log_name: str = "smoke-window.log", timeout: int = 180) -> None:
    """Open the app's window offscreen. It has to start, stay open and log no error."""
    app_log = home / ".cache" / "imgconverter" / "imgconverter.log"
    crashes = app_log.parent / "crashes"
    app_log.unlink(missing_ok=True)
    own_group = {"start_new_session": True} if os.name != "nt" else {}
    with open(logs / log_name, "wb") as output:
        process = subprocess.Popen(
            command, cwd=str(home), env=env,
            stdin=subprocess.DEVNULL, stdout=output, stderr=output, **own_group,
        )
        try:
            deadline = time.monotonic() + timeout
            started = 0.0
            while not started or time.monotonic() < started + 5:
                if process.poll() is not None:
                    raise GateError(f"the window closed with code {process.returncode}")
                if time.monotonic() > deadline:
                    raise GateError(f"the window didn't open within {timeout}s")
                if not started and app_log.is_file() and "started (GUI mode)" in app_log.read_text(
                        encoding="utf-8", errors="replace"):
                    started = time.monotonic()
                time.sleep(0.25)
        finally:
            if os.name == "nt":  # the packaged app is two processes
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=60)
    failures = sorted(crashes.glob("crash-*.txt"))
    if failures:
        raise GateError("the window logged an error:\n"
                        + failures[0].read_text(encoding="utf-8", errors="replace"))


def _explorer_command(python: Path, artifact: Path, *, repo_root: Path, env: dict[str, str],
                      logs: Path) -> str:
    """Install the Explorer menu for the packaged app into a test key and read the command back."""
    completed = _run(
        [str(python), str(repo_root / "packaging" / "gate_samples.py"), "explorer", str(artifact)],
        cwd=repo_root, env=env, log_path=logs / "explorer-register.log", timeout=120,
    )
    return completed.stdout.strip().splitlines()[-1]


def _run_gate(args: argparse.Namespace) -> Path:
    if shutil.which("exiftool") is None:
        raise GateError("ExifTool isn't on PATH, and the metadata tests need it")
    repo_root = Path(args.repo_root).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    _reset_output_dir(output_dir)
    logs = output_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    version = _read_app_version(repo_root)
    gate_timeout = max(60, int(args.timeout))

    with tempfile.TemporaryDirectory(prefix="imgconverter-release-gate-") as temp_name:
        temporary_root = Path(temp_name)
        venv_dir = temporary_root / "venv"
        smoke_home = temporary_root / "home"
        smoke_home.mkdir()
        smoke_workspace = temporary_root / "smoke"
        fixture_input = smoke_workspace / "input"
        fixture_output = smoke_workspace / "output"
        fixture_input.mkdir(parents=True)
        fixture_output.mkdir(parents=True)
        env = _smoke_environment(smoke_home)

        _run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=repo_root,
            env=env,
            log_path=logs / "venv.log",
            timeout=gate_timeout,
        )
        python = _venv_python(venv_dir)
        if not python.is_file():
            raise GateError(f"virtualenv Python was not created at {python}")

        _run(
            [str(python), "-m", "pip", "install", "--upgrade", "pip"],
            cwd=repo_root,
            env=env,
            log_path=logs / "pip-upgrade.log",
            timeout=gate_timeout,
        )
        _run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check",
             "-r", str(repo_root / "requirements.txt")],
            cwd=repo_root,
            env=env,
            log_path=logs / "pip-runtime.log",
            timeout=gate_timeout,
        )
        _run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check",
             ".[all,dev]"],
            cwd=repo_root,
            env=env,
            log_path=logs / "pip-all-dev.log",
            timeout=gate_timeout,
        )
        _run(
            [str(python), "-m", "pip", "check"],
            cwd=repo_root,
            env=env,
            log_path=logs / "pip-check.log",
            timeout=gate_timeout,
        )
        packages = _pip_list(
            python, repo_root=repo_root, env=env, logs=logs, timeout=gate_timeout,
        )
        _check_exe_python(sys.version_info[:2], packages)
        dependencies = _run(
            [str(python), "-m", "pip", "freeze", "--all"],
            cwd=repo_root,
            env=env,
            log_path=logs / "pip-freeze.log",
            timeout=gate_timeout,
        )
        (output_dir / "dependencies.txt").write_text(
            dependencies.stdout, encoding="utf-8",
        )
        _write_json(output_dir / "sbom.json", _build_sbom(packages))

        _run(
            [str(python), "-m", "pytest", "-q", "--basetemp",
             str(temporary_root / "pytest-tmp")],
            cwd=repo_root,
            env={**env, "IMGCONVERTER_SOAK": "1"},  # plus the 300-file RAW batch
            log_path=logs / "pytest.log",
            timeout=gate_timeout,
        )
        tested = {"%d.%d" % sys.version_info[:2]}
        for number, interpreter in enumerate(args.test_python or []):
            tested.add(_suite(
                Path(interpreter), temporary_root / f"venv-extra-{number}", repo_root=repo_root,
                env=env, logs=logs, basetemp=temporary_root / f"pytest-extra-{number}",
                timeout=gate_timeout))
        claimed = _claimed_versions(repo_root)
        if missing := _untested_ends(claimed, tested):
            raise GateError(
                f"pyproject.toml claims Python {claimed[0]} to {claimed[-1]}, but the suite "
                f"didn't run on {' or '.join(missing)}. Pass those interpreters with --test-python, "
                f"or drop the versions that don't pass from the classifiers.")
        floors_venv = temporary_root / "venv-floors"
        _suite(Path(sys.executable), floors_venv, repo_root=repo_root, env=env, logs=logs,
               basetemp=temporary_root / "pytest-floors", timeout=gate_timeout,
               floors=_floor_pins(repo_root, sys.version_info[:2]))
        _check_window([str(_venv_python(floors_venv)), str(repo_root / "imgconverter.py")],
                      home=smoke_home, env=env, logs=logs, log_name="window-floors.log")

        stage_dist = temporary_root / "dist"
        stage_build = temporary_root / "build"
        _run(
            [str(python), "-m", "PyInstaller", "--noconfirm", "--clean",
             "--distpath", str(stage_dist), "--workpath", str(stage_build),
             str(repo_root / "ImgConverter.spec")],
            cwd=repo_root,
            env=env,
            log_path=logs / "pyinstaller.log",
            timeout=gate_timeout,
        )
        built_artifact = stage_dist / ("ImgConverter.exe" if os.name == "nt" else "ImgConverter")
        if not built_artifact.is_file() or built_artifact.stat().st_size == 0:
            raise GateError(f"PyInstaller did not produce {built_artifact}")
        artifact = output_dir / built_artifact.name
        shutil.copy2(built_artifact, artifact)
        _check_bundle(_bundled_names(python, artifact, repo_root=repo_root, env=env,
                                     logs=logs, timeout=gate_timeout))

        samples = str(repo_root / "packaging" / "gate_samples.py")
        _run(
            [str(python), samples, "make", str(fixture_input)],
            cwd=repo_root,
            env=env,
            log_path=logs / "fixture.log",
            timeout=gate_timeout,
        )

        smoke_results: dict[str, dict[str, object]] = {}
        smoke_commands = {
            "version": ["--version"],
            "format_matrix": ["--format-matrix"],
            "backend_info": ["--backend-info"],
            "read_formats": [
                "--input", str(fixture_input), "--output", str(fixture_output / "read"),
                "--format", "png", "--no-recursive", "--workers", "1",
            ],
        }
        for output_format in ("jpeg", "webp", "avif", "jxl", "tiff", "htj2k"):
            smoke_commands[f"write_{output_format}"] = [
                "--files", str(fixture_input / "sample.bmp"),
                "--output", str(fixture_output / f"write-{output_format}"),
                "--format", output_format, "--workers", "1",
            ]
        smoke_commands["write_jpegli"] = [
            "--files", str(fixture_input / "sample.bmp"),
            "--output", str(fixture_output / "write-jpegli"),
            "--format", "jpeg", "--jpegli", "--workers", "1",
        ]
        for name, command_args in smoke_commands.items():
            completed = _run(
                [str(artifact), *command_args],
                cwd=repo_root,
                env=env,
                log_path=logs / f"smoke-{name}.log",
                timeout=300,
            )
            smoke_results[name] = {
                "args": _redact_temporary(command_args, temporary_root),
                "returncode": completed.returncode,
                "stdout": _redact_temporary(completed.stdout, temporary_root),
                "stderr": _redact_temporary(completed.stderr, temporary_root),
            }

        # The exe quietly falls back to Pillow when a Jpegli module wasn't bundled.
        jpegli = smoke_results["write_jpegli"]
        if "jpegli:" in f"{jpegli['stdout']}{jpegli['stderr']}":
            raise GateError("the exe wrote the --jpegli JPEG with Pillow, so Jpegli is missing from the bundle")
        _run(
            [str(python), samples, "check", str(fixture_input), str(fixture_output)],
            cwd=repo_root,
            env=env,
            log_path=logs / "smoke-conversion-verify.log",
            timeout=300,
        )
        _check_window([str(artifact)], home=smoke_home, env=env, logs=logs)
        if os.name == "nt":
            photo = smoke_workspace / "my photos" / "red barn.heic"
            photo.parent.mkdir()
            shutil.copy2(fixture_input / "sample.heic", photo)
            command = _explorer_command(python, artifact, repo_root=repo_root, env=env, logs=logs)
            _run(
                command.replace("%1", str(photo)),
                cwd=smoke_workspace,
                env=env,
                log_path=logs / "smoke-explorer.log",
                timeout=300,
            )
            if not (photo.parent / "converted" / "red barn.jpg").is_file():
                raise GateError(f"the Explorer command converted nothing: {command}")

        installer = None
        if os.name == "nt":
            _run(
                [str(python), str(repo_root / "packaging" / "installers" / "build_installer.py"),
                 "--exe", str(artifact), "--output", str(output_dir)],
                cwd=repo_root,
                env=env,
                log_path=logs / "installer.log",
                timeout=gate_timeout,
            )
            installer = output_dir / f"ImgConverter-Setup-{version}.exe"
            if not installer.is_file():
                raise GateError(f"Inno Setup did not produce {installer.name}")

        artifact_hash = _sha256(artifact)
        sha_path = output_dir / f"{artifact.name}.sha256"
        sha_path.write_text(f"{artifact_hash}  {artifact.name}\n", encoding="utf-8")
        provenance = {
            "schema_version": GATE_SCHEMA_VERSION,
            "app": "ImgConverter",
            "version": version,
            "repository": _git_value(repo_root, "config", "--get", "remote.origin.url"),
            "commit": _git_value(repo_root, "rev-parse", "HEAD"),
            "working_tree_dirty": bool(_git_value(repo_root, "status", "--porcelain")),
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": sys.version,
            },
            "build": {
                "command": "python -m PyInstaller --noconfirm --clean ImgConverter.spec",
                "unsigned": True,
                "codesign": False,
            },
            "artifact": {
                "name": artifact.name,
                "bytes": artifact.stat().st_size,
                "sha256": artifact_hash,
            },
            "smoke": smoke_results,
        }
        _write_json(output_dir / "provenance.json", provenance)
        evidence = {
            name: {
                "bytes": path.stat().st_size,
                "sha256": _sha256(path),
            }
            for name in (
                artifact.name, f"{artifact.name}.sha256", "dependencies.txt",
                "sbom.json", "provenance.json", *([installer.name] if installer else []),
            )
            for path in [output_dir / name]
        }
        manifest = {
            "schema_version": GATE_SCHEMA_VERSION,
            "app": "ImgConverter",
            "version": version,
            "artifact": evidence[artifact.name],
            "evidence": evidence,
            "smoke": smoke_results,
            "tested_python": sorted(tested, key=lambda v: tuple(map(int, v.split(".")))),
            "unsigned": True,
        }
        _write_json(output_dir / "release-manifest.json", manifest)
        checksum_files = [
            artifact, sha_path, output_dir / "dependencies.txt",
            output_dir / "sbom.json", output_dir / "provenance.json",
            output_dir / "release-manifest.json", *([installer] if installer else []),
        ]
        (output_dir / "SHA256SUMS").write_text(
            "".join(f"{_sha256(path)}  {path.name}\n" for path in checksum_files),
            encoding="utf-8",
        )

    return output_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=_repo_root())
    parser.add_argument(
        "--output-dir", type=Path,
        default=_repo_root() / "dist" / "release-gate",
    )
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS,
        help="timeout in seconds for each isolated install/test/build step",
    )
    parser.add_argument(
        "--test-python", type=Path, action="append", metavar="PYTHON",
        help="also run the suite with this interpreter (repeat it). The oldest and newest "
             "versions pyproject.toml claims must both be tested.",
    )
    args = parser.parse_args(argv)
    try:
        output = _run_gate(args)
    except (GateError, OSError, ValueError) as exc:
        print(f"[release-gate] FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"[release-gate] PASS: {output / 'release-manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
