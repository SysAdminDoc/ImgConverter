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


def test_the_guest_runs_the_build_once_and_reports_back():
    config = build_in_vm.user_data(4321)

    assert config.startswith("#cloud-config\n")
    assert config.endswith("runcmd:\n  - [bash, /root/run-build.sh]\n")
    script = config.split("    content: |\n")[1].split("runcmd:")[0].splitlines()
    assert all(line.startswith("      ") for line in script)
    assert "http://10.0.2.2:4321/source.tar.gz" in config
    assert script[-1].strip() == "poweroff"
    assert any("/out/status" in line for line in script)


def test_debians_checksum_list_is_read_by_file_name():
    digest = "a" * 128
    sums = build_in_vm.sha512_sums(f"{digest}  debian-12-genericcloud-amd64.qcow2\n"
                                   f"{'b' * 128} *debian-12-nocloud-amd64.raw\nnot a checksum line\n")

    assert sums == {"debian-12-genericcloud-amd64.qcow2": digest, "debian-12-nocloud-amd64.raw": "b" * 128}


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
    port_holder = {}
    job = build_in_vm.Job(port_holder, archive, out)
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
        assert urllib.request.urlopen(base + "/user-data", timeout=10).read().decode() == \
            build_in_vm.user_data(port_holder["port"])
        assert put("/out/imgconverter_3.9.3_amd64.deb", b"deb") == 201
        assert (out / "imgconverter_3.9.3_amd64.deb").read_bytes() == b"deb"
        for bad in ("/out/../escape.txt", "/out/.hidden", "/out/a/b", "/elsewhere.txt", "/out/"):
            assert put(bad, b"x") == 400, bad
        assert not (tmp_path / "escape.txt").exists()
        assert not job.finished.is_set()
        assert put("/out/status", b"0\n") == 201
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
    assert check_bundle.always_loaded("libpython3.11.so.1.0")
    assert check_bundle.always_loaded("PyQt6/Qt6/plugins/platforms/libqxcb.so")
    assert not check_bundle.always_loaded("PyQt6/Qt6/plugins/platformthemes/libqgtk3.so")
    assert not check_bundle.always_loaded("PyQt6/Qt6/plugins/platforms/libqwayland-egl.so")
