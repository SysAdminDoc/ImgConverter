"""The Linux packaging helpers that run on the build host, tested without a VM."""
import importlib.util
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

LINUX = Path(__file__).resolve().parents[1] / "packaging" / "linux"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"linux_{name}", LINUX / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROOT = LINUX.parents[1]
desktop_entry = _load("desktop_entry")
build_in_vm = _load("build_in_vm")
check_bundle = _load("check_bundle")


def test_every_input_format_has_its_mime_types_listed():
    extensions = desktop_entry.input_extensions()

    assert set(extensions) == desktop_entry.MIME_TYPES.keys() | desktop_entry.NO_MIME_TYPE
    with pytest.raises(SystemExit, match=r"\.zzz"):
        desktop_entry.mime_types(extensions + [".zzz"])


def test_the_desktop_entry_opens_files_and_names_each_type_once():
    entry = desktop_entry.desktop_entry(desktop_entry.input_extensions()).splitlines()

    assert entry[0] == "[Desktop Entry]"
    assert "Exec=imgconverter %F" in entry
    types = next(line for line in entry if line.startswith("MimeType=")).removeprefix("MimeType=")
    assert types.endswith(";")
    listed = types[:-1].split(";")
    assert len(listed) == len(set(listed))
    assert {"image/jpeg", "image/heif", "image/heic", "image/jxl", "image/x-adobe-dng"} <= set(listed)


def test_the_metainfo_names_this_release_and_a_screenshot_in_the_repo():
    import re
    import xml.etree.ElementTree as ET

    version = re.search(r'^APP_VERSION = "([0-9.]+)"', (ROOT / "imgconverter.py").read_text(encoding="utf-8"), re.M)[1]
    released = re.search(rf"^## \[v{re.escape(version)}\] — (\d{{4}}-\d{{2}}-\d{{2}})$",
                         (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    component = ET.parse(LINUX / "io.github.SysAdminDoc.ImgConverter.metainfo.xml").getroot()

    newest = component.find("releases/release")
    assert newest is not None, "add a <release> for each version, newest first"
    assert (newest.get("version"), newest.get("date")) == (version, released[1])
    image = component.find("screenshots/screenshot/image").text
    prefix = "https://raw.githubusercontent.com/SysAdminDoc/ImgConverter/master/"
    assert image.startswith(prefix) and (ROOT / image.removeprefix(prefix)).is_file()


def test_the_guest_runs_the_build_once_and_reports_back():
    config = build_in_vm.user_data(4321)

    assert config.startswith("#cloud-config\n")
    assert config.endswith("runcmd:\n  - [bash, /root/run-build.sh]\n")
    script = config.split("    content: |\n")[1].split("runcmd:")[0].splitlines()
    assert all(line.startswith("      ") for line in script)
    assert "http://10.0.2.2:4321/source.tar.gz" in config
    assert script[-1].strip() == "poweroff"
    assert any("packaging/linux/build.sh http://10.0.2.2:4321 2>&1 | tee" in line for line in script)
    assert any("/out/build-status" in line for line in script)


def test_a_try_on_guest_runs_the_try_script_and_reports_under_its_own_name():
    config = build_in_vm.user_data(4321, "ubuntu-22.04")

    assert "packaging/linux/try_packages.sh http://10.0.2.2:4321 ubuntu-22.04 2>&1 | tee" in config
    assert "http://10.0.2.2:4321/out/ubuntu-22.04-status" in config
    assert config.endswith("  - [bash, /root/run-ubuntu-22.04.sh]\n")
    assert "build.sh" not in config
    assert set(build_in_vm.IMAGES) >= {build_in_vm.BUILD_ON, "ubuntu-22.04"}


def test_the_flathub_guest_builds_the_source_manifest_on_the_build_distro():
    config = build_in_vm.user_data(4321, "flathub")

    assert "packaging/linux/build_flathub.sh http://10.0.2.2:4321 2>&1 | tee" in config
    assert "http://10.0.2.2:4321/out/flathub-status" in config
    assert "try_packages.sh" not in config
    # Flathub's own builder, with its flags: Debian 12's flatpak-builder is too old for them.
    script = (LINUX / "build_flathub.sh").read_text(encoding="utf-8")
    build = script[script.index("flatpak run --env=FLATPAK_BINARY"):].split("\n\n")[0]
    for flag in ("org.flatpak.Builder", "--sandbox", "--compose-url-policy=full", "--mirror-screenshots-url="):
        assert flag in build, flag
    assert 'crashes=$HOME/.cache/imgconverter/crashes' in script and "flathub-crash-" in script


def test_the_flathub_manifest_builds_everything_from_pinned_sources():
    import json

    manifest = json.loads((LINUX / "flathub" / "io.github.SysAdminDoc.ImgConverter.json").read_text(encoding="utf-8"))

    assert manifest["id"] == "io.github.SysAdminDoc.ImgConverter" and manifest["command"] == "imgconverter"
    assert manifest["base"] == "com.riverbankcomputing.PyQt.BaseApp"
    assert manifest["base-version"] == manifest["runtime-version"]
    assert "--share=network" not in json.dumps(manifest)
    names = [module["name"] for module in manifest["modules"]]
    assert names.index("libde265") < names.index("libheif") < names.index("python3-pillow-heif")
    assert names.index("python3-numpy") < names.index("libraw") < names.index("python3-rawpy")
    assert names.index("python3-maturin") < names.index("python3-pillow-jxl-plugin")
    assert names[-1] == "imgconverter"
    for module in manifest["modules"]:
        for source in module["sources"]:
            if isinstance(source, str):  # a generated list of cargo sources next to the manifest
                assert (LINUX / "flathub" / source).is_file(), source
            elif "url" in source:
                assert source["url"].startswith("https://") and len(source.get("sha256", "")) == 64, module["name"]
    app = manifest["modules"][-1]["sources"]
    assert app == [{"type": "dir", "path": "../../..", "skip": ["build", "dist", ".git", ".venv"]}]


def test_debian_and_ubuntu_checksum_lists_are_read_by_file_name():
    digest = "a" * 128
    sums = build_in_vm.checksums(f"{digest}  debian-12-genericcloud-amd64.qcow2\n"
                                 f"{'b' * 128} *debian-12-nocloud-amd64.raw\nnot a checksum line\n"
                                 f"{'c' * 64} *ubuntu-22.04-server-cloudimg-amd64.img\n{'d' * 40}  short.img\n")

    assert sums == {"debian-12-genericcloud-amd64.qcow2": digest, "debian-12-nocloud-amd64.raw": "b" * 128,
                    "ubuntu-22.04-server-cloudimg-amd64.img": "c" * 64}


@pytest.mark.parametrize("platform, expected", [("win32", ["whpx", "tcg"]), ("darwin", ["hvf", "tcg"])])
def test_a_hypervisor_is_tried_before_emulation(platform, expected):
    assert build_in_vm.accelerators(platform) == expected
    assert build_in_vm.accelerators("linux")[-1] == "tcg"


def test_the_guest_can_only_send_plain_file_names_back(tmp_path):
    import http.server

    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"tarball")
    out = tmp_path / "out"
    out.mkdir()
    deb = tmp_path / "imgconverter_3.9.3_amd64.deb"
    deb.write_bytes(b"built deb")
    port_holder = {}
    job = build_in_vm.Job(port_holder, {"source.tar.gz": archive, "dist/imgconverter.deb": deb}, out)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), build_in_vm.make_handler(job))
    port_holder["port"] = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port_holder['port']}"

    def put(path, data):
        request = urllib.request.Request(base + path, data=data, method="PUT")
        try:
            return urllib.request.urlopen(request, timeout=10).status
        except urllib.error.HTTPError as error:
            return error.code

    try:
        assert urllib.request.urlopen(base + "/source.tar.gz", timeout=10).read() == b"tarball"
        assert urllib.request.urlopen(base + "/dist/imgconverter.deb", timeout=10).read() == b"built deb"
        for unknown in ("/dist/../source.tar.gz", "/imgconverter_3.9.3_amd64.deb", "/out/status"):
            with pytest.raises(urllib.error.HTTPError, match="404"):
                urllib.request.urlopen(base + unknown, timeout=10)
        assert urllib.request.urlopen(base + "/user-data", timeout=10).read().decode() == \
            build_in_vm.user_data(port_holder["port"])
        assert put("/out/imgconverter_3.9.3_amd64.deb", b"deb") == 201
        assert (out / "imgconverter_3.9.3_amd64.deb").read_bytes() == b"deb"
        for bad in ("/out/../escape.txt", "/out/.hidden", "/out/a/b", "/elsewhere.txt", "/out/"):
            assert put(bad, b"x") == 400, bad
        # A refused upload is still read, or Windows resets the connection before the client sees the 400.
        assert put("/out/../escape.txt", b"x" * 4_000_000) == 400
        assert not (tmp_path / "escape.txt").exists()
        assert not job.finished.is_set()
        assert put("/out/ubuntu-22.04-status", b"1\n") == 201
        assert not job.finished.is_set()
        assert put("/out/build-status", b"0\n") == 201
        assert job.finished.is_set() and job.status == 0
    finally:
        server.shutdown()
        server.server_close()


def test_the_bundle_check_reads_ldd_and_objdump():
    ldd = ("\tlinux-vdso.so.1 (0x00007ffd)\n"
           "\tlibxcb-cursor.so.0 => not found\n"
           "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f)\n"
           "\tlibxcb-cursor.so.0 => not found\n")
    objdump = ("0000 DF *UND* 0000 (GLIBC_2.2.5) memcpy\n"
               "0000 DF *UND* 0000 (GLIBC_2.34) __libc_start_main\n"
               "0000 DF *UND* 0000 (GLIBC_2.28) fcntl64\n")

    assert check_bundle.missing_libraries(ldd) == ["libxcb-cursor.so.0"]
    assert check_bundle.glibc_floor(objdump) == (2, 34)
    assert check_bundle.glibc_floor("") == (2, 2)
    assert check_bundle.glibcxx_need(objdump) == 0
    assert check_bundle.always_loaded("libpython3.11.so.1.0")
    assert check_bundle.always_loaded("PyQt6/Qt6/plugins/platforms/libqxcb.so")
    assert not check_bundle.always_loaded("PyQt6/Qt6/plugins/platformthemes/libqgtk3.so")
    assert not check_bundle.always_loaded("PyQt6/Qt6/plugins/platforms/libqwayland-egl.so")


def test_the_libstdcxx_floor_names_the_gcc_release_that_first_had_each_symbol():
    objdump = ("0000 DF *UND* 0000 (GLIBCXX_3.4.21) _ZNSt7__cxx1112basic_string\n"
               "0000 DF *UND* 0000 (GLIBCXX_3.4.29) _ZNSt15__exception_ptr\n"
               "0000 DF *UND* 0000 (CXXABI_1.3.13) __cxa_init_primary_exception\n")

    assert check_bundle.glibcxx_need(objdump) == 29
    assert check_bundle.gcc_for(29) == "11"
    assert check_bundle.gcc_for(28) == "9.3"
    assert check_bundle.gcc_for(10) == "8"  # older than any table entry: any supported distro has it
    assert check_bundle.gcc_for(0) == "0"
    assert check_bundle.gcc_for(99) is None  # newer than the table: the check stops and says so
